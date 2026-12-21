import contextlib
import datetime
import errno
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from _common import atomic_write_text, expand_path, file_lock, nudge_disabled, nudge_stamp


HOOK_DIR = Path(__file__).resolve().parent
TEST_TEMP_PREFIX = "harness-test-"


def parse_time_scale(value):
    """HARNESS_TEST_TIME_SCALE only relaxes limits, so values that are below 1.0 or cannot be parsed as finite numbers fall back to 1.0."""
    try:
        scale = float(value)
    except (TypeError, ValueError):
        return 1.0
    return scale if math.isfinite(scale) and scale >= 1.0 else 1.0


TEST_TIME_SCALE = parse_time_scale(os.environ.get("HARNESS_TEST_TIME_SCALE"))


def scaled(seconds):
    return seconds * TEST_TIME_SCALE


def bundle_child_time_scale():
    return TEST_TIME_SCALE * 3


def repository_root():
    candidate = HOOK_DIR.parent.parent
    if (candidate / "install.py").is_file():
        return candidate
    configured = os.environ.get("HARNESS_REPO")
    if configured and (Path(configured) / "install.py").is_file():
        return Path(configured).resolve()
    candidate = Path.cwd()
    if (candidate / "install.py").is_file():
        return candidate.resolve()
    raise RuntimeError("cannot locate repository root")


def native_shell(name):
    if os.name != "nt":
        return shutil.which(name)

    launcher_dirs = ("system32", "sysnative", "windowsapps")

    def find_on_path(executable, skip_launchers=False):
        for directory in os.environ.get("PATH", os.defpath).split(os.pathsep):
            if not directory:
                continue
            directory = os.path.abspath(directory)
            normalized_dir = os.path.normcase(directory)
            if sys.version_info >= (3, 12):
                candidate = shutil.which(os.path.join(directory, executable))
            else:
                # Older Python applies PATHEXT only to bare names. Putting the current directory last keeps it from being prepended.
                candidate = shutil.which(executable, path=directory + os.pathsep + os.curdir)
            if not candidate or os.path.normcase(os.path.abspath(os.path.dirname(candidate))) != normalized_dir:
                continue
            if skip_launchers and any(part.lower() in launcher_dirs for part in Path(candidate).parts):
                continue
            return candidate
        return None

    shell = find_on_path(name, skip_launchers=True)
    if shell:
        return shell
    git = find_on_path("git")
    if not git:
        return None
    git_dir = Path(git).absolute().parent
    if git_dir.name.lower() not in ("cmd", "bin") or any(part.lower() in launcher_dirs for part in git_dir.parts):
        return None
    root = git_dir.parent
    if git_dir.name.lower() == "bin" and root.name.lower() == "mingw64":
        root = root.parent
    for directory in (root / "bin", root / "usr" / "bin"):
        candidate = directory / (name + ".exe")
        if candidate.is_file():
            return str(candidate)
    return None


REPO = repository_root()
BUNDLE_BUILD_TESTS = (REPO / "bundle-terms.txt").is_file()
TEST_MACHINE = os.environ.get("HARNESS_TEST_MACHINE") or ("fixture" if BUNDLE_BUILD_TESTS else sorted(
    path.stem for path in (REPO / "machines").glob("*.json")
    if not path.name.endswith(".local.json")
)[0])


def update_git_environment(home):
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(
        HOME=str(home), USERPROFILE=str(home), XDG_CONFIG_HOME=str(home / ".config"),
        CLAUDE_HOOKS_HOME=str(home), GIT_CONFIG_GLOBAL=str(home / ".gitconfig"),
        GIT_CONFIG_NOSYSTEM="1",
    )
    return mock.patch.dict(os.environ, environment, clear=True)


class SkillImplementerTests(unittest.TestCase):
    def test_only_delegate_and_setup_name_codex_exec(self):
        offending = [
            str(path.relative_to(REPO))
            for path in sorted((REPO / "claude" / "skills").glob("*/SKILL.md"))
            if path.parent.name not in {"delegate", "setup"}
            and "codex exec" in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(offending, [], "Skills naming codex exec: " + ", ".join(offending))

    def test_delegate_skill_carries_both_branches(self):
        text = (REPO / "claude" / "skills" / "delegate" / "SKILL.md").read_text(encoding="utf-8")
        for expected in ("codex_first", "SendMessage", "Delegating to a Sonnet agent", "--sandbox workspace-write"):
            with self.subTest(expected=expected):
                self.assertIn(expected, text)


class TestTimeScaleTests(unittest.TestCase):
    def test_default(self):
        self.assertEqual(parse_time_scale(None), 1.0)

    def test_valid_value(self):
        self.assertEqual(parse_time_scale("2.5"), 2.5)

    def test_value_below_one(self):
        self.assertEqual(parse_time_scale("0.5"), 1.0)

    def test_invalid_value(self):
        for value in ("invalid", "nan", "inf"):
            with self.subTest(value=value):
                self.assertEqual(parse_time_scale(value), 1.0)


class AtomicWriteTextTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix=TEST_TEMP_PREFIX)
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()

    def test_creates_parent_directory_and_writes_lf_only(self):
        path = self.base / "new-dir/x.txt"
        self.assertFalse(path.parent.exists())
        atomic_write_text(path, "a\nb\n")
        content = path.read_bytes()
        self.assertEqual(content, b"a\nb\n")
        self.assertNotIn(b"\r", content)

    def test_overwrites_existing_file(self):
        path = self.base / "x.txt"
        path.write_text("before", encoding="utf-8")
        atomic_write_text(path, "after")
        self.assertEqual(path.read_text(encoding="utf-8"), "after")
        self.assertEqual(list(self.base.iterdir()), [path])

    def test_failing_replace_leaves_no_temp_file(self):
        path = self.base / "outdir"
        path.mkdir()
        with self.assertRaises(OSError):
            atomic_write_text(path, "content")
        self.assertEqual(list(self.base.glob("*.tmp")), [])

    def test_permission_error_replace_retries(self):
        path = self.base / "x.txt"
        path.write_text("before", encoding="utf-8")
        original_replace = Path.replace
        attempts = 0

        def replace(source, target):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                error = PermissionError("target is busy")
                error.winerror = 5
                raise error
            return original_replace(source, target)

        with mock.patch.object(Path, "replace", autospec=True, side_effect=replace), mock.patch("_common.time.sleep") as sleep:
            atomic_write_text(path, "after")
        self.assertEqual(attempts, 2)
        sleep.assert_called_once_with(0.05)
        self.assertEqual(path.read_text(encoding="utf-8"), "after")
        self.assertEqual(list(self.base.iterdir()), [path])

    def test_permanent_permission_error_cleans_temporary(self):
        path = self.base / "x.txt"
        path.write_text("before", encoding="utf-8")
        error = PermissionError("target is busy")
        error.winerror = 32
        with (
            mock.patch.object(Path, "replace", side_effect=error) as replace,
            mock.patch("_common.time.sleep") as sleep,
        ):
            with self.assertRaisesRegex(PermissionError, "target is busy"):
                atomic_write_text(path, "after")
        self.assertEqual(replace.call_count, 6)
        self.assertEqual(sleep.call_args_list, [mock.call(0.05 * attempt) for attempt in range(1, 6)])
        self.assertEqual(path.read_text(encoding="utf-8"), "before")
        self.assertEqual(list(self.base.iterdir()), [path])

    def test_other_permission_errors_do_not_retry(self):
        for winerror in (None, 13):
            with self.subTest(winerror=winerror):
                path = self.base / "x.txt"
                error = PermissionError("not retryable")
                if winerror is not None:
                    error.winerror = winerror
                with (
                    mock.patch.object(Path, "replace", side_effect=error) as replace,
                    mock.patch("_common.time.sleep") as sleep,
                ):
                    with self.assertRaises(PermissionError):
                        atomic_write_text(path, "content")
                replace.assert_called_once()
                sleep.assert_not_called()
                self.assertEqual(list(self.base.iterdir()), [])

    def test_read_only_target_does_not_retry(self):
        path = self.base / "x.txt"
        path.write_text("before", encoding="utf-8")
        path.chmod(0o444)
        try:
            with mock.patch("_common.time.sleep") as sleep:
                if os.name == "nt":
                    with self.assertRaises(PermissionError):
                        atomic_write_text(path, "after")
                else:
                    atomic_write_text(path, "after")
            sleep.assert_not_called()
            self.assertEqual(path.read_text(encoding="utf-8"), "before" if os.name == "nt" else "after")
            self.assertEqual(list(self.base.iterdir()), [path])
        finally:
            path.chmod(0o666)

    def test_read_only_parent_does_not_retry(self):
        path = self.base / "x.txt"
        if os.name == "nt":
            path.parent.chmod(0o444)
        try:
            with (
                mock.patch.object(Path, "replace", autospec=True, side_effect=Path.replace) as replace,
                mock.patch("_common.os.access", return_value=False) as access,
                mock.patch("_common.time.sleep") as sleep,
            ):
                if os.name == "nt":
                    atomic_write_text(path, "content")
                    replace.assert_called_once()
                    access.assert_not_called()
                    self.assertEqual(path.read_text(encoding="utf-8"), "content")
                else:
                    with self.assertRaisesRegex(PermissionError, "parent directory is not writable"):
                        atomic_write_text(path, "content")
                    replace.assert_not_called()
                    access.assert_called_once_with(path.parent, os.W_OK)
            sleep.assert_not_called()
            self.assertEqual(list(self.base.iterdir()), [path] if os.name == "nt" else [])
        finally:
            if os.name == "nt":
                path.parent.chmod(0o666)

    def test_retry_checks_writability_once(self):
        path = self.base / "x.txt"
        path.write_text("before", encoding="utf-8")
        error = PermissionError("target is busy")
        error.winerror = 33
        with (
            mock.patch.object(Path, "replace", side_effect=error),
            mock.patch("_common.os.access", return_value=True) as access,
            mock.patch("_common.time.sleep"),
        ):
            with self.assertRaises(PermissionError):
                atomic_write_text(path, "after")
        self.assertEqual(access.call_args_list, [] if os.name == "nt" else [mock.call(path.parent, os.W_OK)])
        self.assertEqual(list(self.base.iterdir()), [path])

    def test_sequential_writes_keep_second_content(self):
        path = self.base / "x.txt"
        atomic_write_text(path, "first")
        atomic_write_text(path, "second")
        self.assertEqual(path.read_text(encoding="utf-8"), "second")
        self.assertEqual(list(self.base.iterdir()), [path])


class FileLockTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix=TEST_TEMP_PREFIX)
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name).resolve() / "nested" / "shared.json"

    def test_shared_path_expansion(self):
        home = self.path.parent
        cases = [("~", home), ("~/x", home / "x"), ("rel", home / "rel"), (".", home)]
        if os.name == "nt":
            cases.extend([("C:transcripts", home / "transcripts"), ("Z:transcripts", home / "transcripts"),
                          ("/rooted", home / "rooted"), ("C:/abs", Path("C:/abs"))])
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(expand_path(value, home), expected)
        with self.assertRaisesRegex(ValueError, "unsupported home form"):
            expand_path("~nosuchuser", home)

    def test_shared_path_rejects_empty_and_absolute_home_tails(self):
        for value in ("", "~//x", "~/\\x", "~/C:/abs"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                expand_path(value, self.path.parent)

    def test_shared_path_repo_placeholder_requires_repo(self):
        home, repo = self.path.parent, self.path.parent / "repo"
        for value, expected in (("<repo>", repo), ("<repo>/x", repo / "x"), ("<repo>\\x", repo / "x")):
            with self.subTest(value=value):
                self.assertEqual(expand_path(value, home, repo), expected)
                with self.assertRaisesRegex(ValueError, "<repo> is not available here"):
                    expand_path(value, home)

    def test_shared_path_home_tail_rejects_parent_segments(self):
        home, repo = self.path.parent, self.path.parent / "repo"
        values = ["~/../x", "~/a/../../x", "~\\a\\..\\x", "<repo>/../../secrets",
                  "<repo>/C:/Windows", "<repo>//rooted", "../../secrets", "a/../x"]
        if os.name == "nt":
            values.extend(["C:../../x", "/../../x", "\\..\\x"])
        for value in values:
            with self.subTest(value=value), self.assertRaises(ValueError):
                expand_path(value, home, repo)
        for repository in (None, repo):
            with self.subTest(repo=repository), self.assertRaisesRegex(ValueError, "invalid repository placeholder"):
                expand_path("<repo>foo", home, repository)
        for value, expected in (("~/a/./x", home / "a/x"), ("a/./x", home / "a/x"), ("<repo>/a/./x", repo / "a/x")):
            self.assertEqual(expand_path(value, home, repo), expected)

    def test_lock_creates_parent_and_retains_file(self):
        lock = self.path.with_name(self.path.name + ".lock")
        with file_lock(self.path):
            self.assertTrue(lock.is_file())
        self.assertTrue(lock.is_file())
        self.assertFalse(self.path.exists())
        with file_lock(self.path, timeout=0):
            pass

    def test_zero_timeout_attempts_once_without_sleep(self):
        with file_lock(self.path), mock.patch("_common.time.sleep") as sleep:
            with self.assertRaises(TimeoutError) as raised:
                with file_lock(self.path, timeout=0):
                    self.fail("contended lock acquired")
        self.assertEqual(str(raised.exception), f"lock on {self.path} held by another process")
        sleep.assert_not_called()

    def test_lock_releases_after_body_exception(self):
        with self.assertRaisesRegex(ValueError, "body failed"):
            with file_lock(self.path):
                raise ValueError("body failed")
        with file_lock(self.path, timeout=0):
            pass

    def test_contended_lock_retries_until_timeout(self):
        with file_lock(self.path), mock.patch("_common.time.monotonic", side_effect=[0, 0, 0.1]), mock.patch("_common.time.sleep") as sleep:
            with self.assertRaises(TimeoutError):
                with file_lock(self.path, timeout=0.1):
                    self.fail("contended lock acquired")
        sleep.assert_called_once_with(0.05)

    def test_unsupported_lock_fails_without_sleep(self):
        target = "msvcrt.locking" if os.name == "nt" else "fcntl.flock"
        error = OSError(38, "Function not implemented")
        with mock.patch(target, side_effect=error) as lock, mock.patch("_common.time.sleep") as sleep:
            with self.assertRaises(OSError) as raised:
                with file_lock(self.path):
                    self.fail("unsupported lock acquired")
        self.assertIs(raised.exception, error)
        lock.assert_called_once()
        sleep.assert_not_called()

    def test_existing_lock_parent_does_not_call_mkdir(self):
        with file_lock(self.path):
            pass
        with mock.patch.object(Path, "mkdir", side_effect=AssertionError("unexpected mkdir")):
            with file_lock(self.path, timeout=0):
                pass

    @unittest.skipIf(os.name == "nt", "POSIX permission errors are not contention")
    def test_permission_error_fails_without_sleep(self):
        error = OSError(13, "Permission denied")
        with mock.patch("fcntl.flock", side_effect=error) as lock, mock.patch("_common.time.sleep") as sleep:
            with self.assertRaises(OSError) as raised:
                with file_lock(self.path):
                    self.fail("permission error acquired lock")
        self.assertIs(raised.exception, error)
        lock.assert_called_once()
        sleep.assert_not_called()

    def test_discard_keeps_lock_after_failed_unsupported_acquisition(self):
        target = "msvcrt.locking" if os.name == "nt" else "fcntl.flock"
        error = OSError(37, "No locks available")
        with mock.patch(target, side_effect=error), mock.patch("_common.time.sleep") as sleep:
            with self.assertRaises(OSError) as raised:
                with file_lock(self.path, discard=True):
                    self.fail("unsupported lock acquired")
        self.assertIs(raised.exception, error)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path.with_name(self.path.name + ".lock")])
        sleep.assert_not_called()

    def test_discard_timeout_keeps_holders_lock(self):
        lock = self.path.with_name(self.path.name + ".lock")
        with file_lock(self.path):
            with self.assertRaises(TimeoutError):
                with file_lock(self.path, timeout=0, discard=True):
                    self.fail("contended lock acquired")
            self.assertTrue(lock.exists())
            with self.assertRaises(TimeoutError):
                with file_lock(self.path, timeout=0):
                    self.fail("holder lost its lock")

    def test_discard_acquisition_failure_preserves_guarded_file_lock(self):
        self.path.parent.mkdir(parents=True)
        self.path.touch()
        target = "msvcrt.locking" if os.name == "nt" else "fcntl.flock"
        with mock.patch(target, side_effect=OSError(37, "No locks available")):
            with self.assertRaises(OSError):
                with file_lock(self.path, discard=True):
                    self.fail("unsupported lock acquired")
        self.assertTrue(self.path.with_name(self.path.name + ".lock").exists())

    def test_discard_acquisition_failure_never_attempts_unlink(self):
        target = "msvcrt.locking" if os.name == "nt" else "fcntl.flock"
        error = OSError(37, "No locks available")
        with mock.patch(target, side_effect=error), mock.patch.object(Path, "unlink") as unlink:
            with self.assertRaises(OSError) as raised:
                with file_lock(self.path, discard=True):
                    self.fail("unsupported lock acquired")
        self.assertIs(raised.exception, error)
        unlink.assert_not_called()

    def test_discard_unlink_failure_still_releases_lock(self):
        with mock.patch.object(Path, "unlink", side_effect=PermissionError("cannot unlink")) as unlink:
            with file_lock(self.path, discard=True):
                pass
        unlink.assert_called_once_with(missing_ok=True)
        with file_lock(self.path, timeout=0):
            pass

    @unittest.skipIf(os.name == "nt", "POSIX inode validation")
    def test_discard_after_reopen_deadline_respects_contention(self):
        import errno
        import fcntl

        lock = self.path.with_name(self.path.name + ".lock")
        original_stat, original_flock = os.stat, fcntl.flock
        for failure in (None, errno.EAGAIN, errno.ENOLCK):
            calls = 0
            attempts = 0

            def replaced_stat(path, *args, **kwargs):
                nonlocal calls
                info = original_stat(path, *args, **kwargs)
                if Path(path) == lock:
                    calls += 1
                    if calls <= 4:
                        return mock.Mock(st_ino=info.st_ino + 1, st_dev=info.st_dev)
                return info

            def flock(fd, operation):
                nonlocal attempts
                if operation & fcntl.LOCK_EX:
                    attempts += 1
                    if attempts > 5:
                        self.fail("inode retry is unbounded")
                    if failure is not None and attempts == 5:
                        raise OSError(failure, "lock failed")
                return original_flock(fd, operation)

            with self.subTest(failure=failure), mock.patch("_common.os.stat", side_effect=replaced_stat), mock.patch.object(fcntl, "flock", side_effect=flock):
                with self.assertRaises(TimeoutError):
                    with file_lock(self.path, timeout=0, discard=True):
                        self.fail("replaced lock acquired")
            self.assertEqual(lock.exists(), failure is not None)

    def test_discard_removes_lock_when_guarded_file_is_absent(self):
        with file_lock(self.path, discard=True):
            self.assertTrue(self.path.with_name(self.path.name + ".lock").exists())
        self.assertEqual(list(self.path.parent.iterdir()), [])

    def test_discard_keeps_lock_when_guarded_file_exists(self):
        with file_lock(self.path, discard=True):
            self.path.touch()
        self.assertTrue(self.path.exists())
        self.assertTrue(self.path.with_name(self.path.name + ".lock").exists())

    def test_discard_runs_on_body_exception(self):
        with self.assertRaisesRegex(ValueError, "body failed"):
            with file_lock(self.path, discard=True):
                raise ValueError("body failed")
        self.assertEqual(list(self.path.parent.iterdir()), [])

    @unittest.skipIf(os.name == "nt", "POSIX inode validation")
    def test_repeated_inode_replacement_respects_zero_timeout(self):
        lock = self.path.with_name(self.path.name + ".lock")
        original_stat = os.stat
        calls = 0

        def replaced_stat(path, *args, **kwargs):
            nonlocal calls
            info = original_stat(path, *args, **kwargs)
            if Path(path) != lock:
                return info
            calls += 1
            if calls > 5:
                self.fail("inode replacement retry is unbounded")
            return mock.Mock(st_ino=info.st_ino + calls, st_dev=info.st_dev)

        with mock.patch("_common.os.stat", side_effect=replaced_stat), mock.patch("_common.time.sleep") as sleep:
            with self.assertRaises(TimeoutError):
                with file_lock(self.path, timeout=0):
                    self.fail("replaced lock acquired")
        self.assertEqual(calls, 4)
        sleep.assert_not_called()

    @unittest.skipIf(os.name == "nt", "POSIX inode validation")
    def test_lock_reopens_removed_or_replaced_inode(self):
        import fcntl

        lock = self.path.with_name(self.path.name + ".lock")
        original = fcntl.flock
        for recreate in (False, True):
            acquisitions = []

            def flock(fd, operation):
                if operation & fcntl.LOCK_EX:
                    if not acquisitions:
                        lock.unlink()
                        if recreate:
                            lock.touch()
                    info = os.fstat(fd)
                    acquisitions.append((info.st_ino, info.st_dev))
                return original(fd, operation)

            with self.subTest(recreate=recreate), mock.patch.object(fcntl, "flock", side_effect=flock):
                with file_lock(self.path, timeout=0):
                    current = lock.stat()
                    self.assertEqual(len(acquisitions), 2)
                    if recreate:
                        # Without a recreate, ext4 hands the reopened file the inode it just freed, so only the recreated case guarantees a different inode.
                        self.assertNotEqual(acquisitions[0], acquisitions[1])
                    self.assertEqual(acquisitions[-1], (current.st_ino, current.st_dev))


class HookCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix=TEST_TEMP_PREFIX)
        cls.home = Path(cls.temporary.name).resolve()

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def run_hook(self, name, payload=None, raw=None, limit=3.0):
        environment = os.environ.copy()
        environment["CLAUDE_HOOKS_HOME"] = str(self.home)
        if raw is None:
            raw = "" if payload is None else json.dumps(payload)
        started = time.perf_counter()
        completed = subprocess.run(
            [sys.executable, str(HOOK_DIR / name)],
            input=raw,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=environment,
            timeout=scaled(5),
            check=False,
        )
        elapsed = time.perf_counter() - started
        print(f"TIMING {name} {elapsed:.3f}s", flush=True)
        # The regression limit is multiplied by HARNESS_TEST_TIME_SCALE.
        applied_limit = scaled(limit)
        self.assertLess(elapsed, applied_limit, f"{name} took {elapsed:.3f}s, limit {applied_limit:.3f}s")
        return completed


class TempSweepTests(unittest.TestCase):
    def setUp(self):
        import temp_sweep

        self.module = temp_sweep
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix=TEST_TEMP_PREFIX))).resolve()
        self.home = self.base / "home"
        self.root = self.base / "Temp"
        self.root.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {
            key: str(self.home) for key in ("CLAUDE_HOOKS_HOME", "HOME", "USERPROFILE", "XDG_CONFIG_HOME")
        }))
        self.stamp = self.home / ".claude" / "local" / "temp-sweep.json"
        self.old = time.time() - 48 * 3600

    def age(self, *paths):
        for path in paths:
            os.utime(path, (self.old, self.old))

    def guid(self, number, parent=None):
        return (parent or self.root) / f"12345678-abcd-1234-abcd-{number:012d}.tmp"

    def run_cli(self, *options):
        return subprocess.run(
            [sys.executable, str(HOOK_DIR / "temp_sweep.py"), "--root", str(self.root), *options],
            capture_output=True, text=True, check=False, timeout=scaled(5),
        )

    def test_cli_removes_only_old_verified_candidates(self):
        scoped, empty, unpacker, headless = (
            self.root / name for name in (
                "scoped_dir12_34", "scoped_dir12_35", "chrome_chrome_Unpacker_BeginUnzipping12_36", "HeadlessChrome37"
            )
        )
        crx = scoped / "CRX_INSTALL" / "nested"
        crx.mkdir(parents=True)
        for folder in (empty, unpacker, headless):
            folder.mkdir()
        removable = {
            self.guid(1, scoped): b"Cr24 content",
            crx / "manifest.json": b"{}",
            unpacker / "extension": b"unpacked",
            headless / "file": b"headless",
            self.guid(2).with_suffix(".TMP"): b"Cr24",
            self.guid(3): b"",
        }
        young = self.root / "scoped_dir12_38"
        young.mkdir()
        recent_child = self.root / "HeadlessChrome39"
        recent_child.mkdir()
        # A recent directory alone is enough to keep the entire candidate.
        recent_nested = recent_child / "nested"
        recent_nested.mkdir()
        unknown = self.root / "scoped_dir12_40"
        bad_header = self.root / "scoped_dir12_41"
        unrelated = self.root / "profile"
        for folder in (unknown, bad_header, unrelated):
            folder.mkdir()
        keep = {
            self.guid(4): b"Cr25",
            self.guid(5, bad_header): b"Cr25",
            self.guid(6, unrelated): b"Cr24",
            unknown / "Preferences": b"{}",
            self.guid(7, unknown): b"Cr24",
        }
        for path, data in (removable | keep).items():
            path.write_bytes(data)
        self.age(*removable, *keep, crx, crx.parent, scoped, empty, unpacker, headless,
                 recent_child, unknown, bad_header, unrelated)
        expected = {
            "root": str(self.root), "removed_dirs": 4, "removed_files": 2,
            "bytes_freed": sum(map(len, removable.values())),
            "skipped_young": 2, "skipped_locked": 0, "skipped_unknown": 3,
        }
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                options = ["--dry-run"] if dry_run else []
                result = self.run_cli("--json", *options)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), dict(expected, dry_run=dry_run))
                for path in (*removable, scoped, empty, unpacker, headless):
                    self.assertEqual(path.exists(), dry_run, path)
                for path in (*keep, young, recent_nested):
                    self.assertTrue(path.exists(), path)

    def test_sweep_removes_only_old_harness_test_directories(self):
        old = self.root / (TEST_TEMP_PREFIX + "x")
        young = self.root / (TEST_TEMP_PREFIX + "young")
        anonymous = self.root / "tmpabc123"
        nested = anonymous / old.name
        file = self.root / (TEST_TEMP_PREFIX + "file")
        for folder in (old, young, anonymous, nested):
            folder.mkdir()
        payload = old / "fixture"
        payload.write_bytes(b"fixture")
        file.write_bytes(b"keep")
        self.age(old, payload, anonymous, nested, file)

        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                counts, status = self.module.sweep(self.root, dry_run=dry_run)
                self.assertEqual(status, 0)
                self.assertEqual(counts["removed_dirs"], 1)
                self.assertEqual(counts["removed_files"], 0)
                self.assertEqual(counts["bytes_freed"], len(b"fixture"))
                self.assertEqual(counts["skipped_young"], 1)
                self.assertEqual(old.exists(), dry_run)
                self.assertEqual(payload.exists(), dry_run)
                for path in (young, anonymous, nested, file):
                    self.assertTrue(path.exists(), path)

    @unittest.skipUnless(os.name == "nt", "requires Windows read-only file deletion rules")
    def test_sweep_removes_read_only_harness_test_files(self):
        folder = self.root / (TEST_TEMP_PREFIX + "read-only")
        folder.mkdir()
        payload = folder / "fixture"
        payload.write_bytes(b"fixture")
        git = shutil.which("git")
        if git:
            with update_git_environment(self.home):
                for args in (
                    ["init", "-q"],
                    ["add", payload.name],
                    ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "core.hooksPath=",
                     "commit", "-qm", "Test fixture"],
                ):
                    result = subprocess.run(
                        [git, *args], cwd=folder, capture_output=True, text=True, check=False, timeout=scaled(10),
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
        self.age(folder, *folder.rglob("*"))
        payload.chmod(0o444)

        counts, status = self.module.sweep(self.root)
        self.assertEqual(status, 0)
        self.assertEqual(counts["removed_dirs"], 1)
        self.assertEqual(counts["skipped_locked"], 0)
        self.assertFalse(folder.exists())

    @unittest.skipUnless(os.name == "nt", "requires Windows exclusive file handles")
    def test_exclusively_open_guid_is_locked(self):
        import _winapi

        for data in (b"", b"Cr24"):
            with self.subTest(data=data):
                path = self.guid(1)
                path.write_bytes(data)
                self.age(path)
                handle = _winapi.CreateFile(
                    str(path), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0
                )
                try:
                    result = self.run_cli("--json")
                finally:
                    _winapi.CloseHandle(handle)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)["skipped_locked"], 1)
                self.assertEqual(path.read_bytes(), data)

    def test_links_at_root_and_inside_candidate_are_skipped(self):
        target = self.base / "target"
        target.mkdir()
        sentinel = target / "keep"
        sentinel.write_bytes(b"fixture")
        parent = self.root / "scoped_dir12_34"
        nested = parent / "CRX_INSTALL" / "nested"
        nested.mkdir(parents=True)
        links = (self.root / "HeadlessChrome12", nested / "link")
        for link in links:
            try:
                if os.name == "nt":
                    import _winapi

                    _winapi.CreateJunction(str(target), str(link))
                else:
                    link.symlink_to(target, target_is_directory=True)
            except (AttributeError, ImportError, OSError) as exc:
                self.skipTest(f"linked folder creation unavailable: {exc}")
        self.age(parent, nested.parent, nested)
        result = self.run_cli("--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["skipped_unknown"], 2)
        self.assertEqual(sentinel.read_bytes(), b"fixture")
        self.assertTrue(all(link.is_dir() for link in links))

    def test_partial_directory_removal_counts_only_deleted_bytes(self):
        folder = self.root / "HeadlessChrome12"
        folder.mkdir()
        removed, kept = folder / "removed", folder / "kept"
        removed.write_bytes(b"removed")
        kept.write_bytes(b"kept")
        later = self.guid(1)
        later.write_bytes(b"Cr24")
        self.age(folder, removed, kept, later)

        def rmtree(path, *, onerror):
            self.assertEqual(path, folder)
            removed.unlink()
            onerror(os.unlink, kept, (PermissionError, PermissionError("locked"), None))

        with mock.patch.object(self.module.shutil, "rmtree", side_effect=rmtree):
            counts, status = self.module.sweep(self.root)
        self.assertEqual(status, 0)
        self.assertEqual((counts["removed_dirs"], counts["removed_files"], counts["skipped_locked"]), (0, 1, 1))
        self.assertEqual(counts["bytes_freed"], len(b"removedCr24"))
        self.assertTrue(kept.exists())
        self.assertFalse(later.exists())

    def test_cli_age_and_missing_root(self):
        for age in ("0", "-1", "nan", "inf", "invalid"):
            with self.subTest(age=age):
                self.assertEqual(self.run_cli("--max-age-hours", age).returncode, 2)
        path = self.guid(1)
        path.write_bytes(b"Cr24")
        recent = time.time() - 60
        os.utime(path, (recent, recent))
        result = self.run_cli("--dry-run", "--max-age-hours", "0.01")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("would remove 0 folders and 1 files, 4 B freed;", result.stdout)
        self.assertTrue(path.exists())
        result = self.run_cli("--root", str(self.base / "missing"), "--json")
        self.assertEqual(result.returncode, 1, result.stderr)

    def test_default_root_uses_local_temp_when_present(self):
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.base)}):
            self.assertEqual(self.module.default_root(), self.root)
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.base / "missing")}), \
                mock.patch.object(self.module.tempfile, "gettempdir", return_value=str(self.base)):
            self.assertEqual(self.module.default_root(), self.base)

    def test_hook_stamps_once_per_day_and_spawns_detached(self):
        old_result = {"removed_dirs": 7}
        atomic_write_text(self.stamp, json.dumps({"last_run": "2000-01-01", "last_result": old_result}))
        flags = ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW")
        with contextlib.ExitStack() as stack:
            for flag, value in zip(flags, (8, 512, 134217728)):
                stack.enter_context(mock.patch.object(subprocess, flag, value, create=True))
            spawn = stack.enter_context(mock.patch.object(subprocess, "Popen"))
            stack.enter_context(mock.patch.object(sys, "platform", "win32"))
            stack.enter_context(mock.patch.object(sys, "stdin", io.StringIO("{invalid")))
            output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            write = stack.enter_context(mock.patch.object(self.module, "atomic_write_text", wraps=atomic_write_text))
            scan = stack.enter_context(mock.patch.object(self.module, "sweep"))
            for _ in range(2):
                self.assertEqual(self.module.main(["--hook"]), 0)
        self.assertEqual(output.getvalue(), "")
        write.assert_called_once()
        scan.assert_not_called()
        self.assertEqual(json.loads(self.stamp.read_text(encoding="utf-8")), {
            "last_run": self.module.datetime.date.today().isoformat(), "last_result": old_result,
        })
        spawn.assert_called_once_with(
            [sys.executable, str(HOOK_DIR / "temp_sweep.py"), "--run-from-hook"],
            creationflags=8 | 512 | 134217728, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True,
        )

    def test_hook_swallows_exceptions_and_exits_silently(self):
        with mock.patch.object(sys, "platform", "win32"), mock.patch.object(sys, "stdin", io.StringIO()), \
                mock.patch.object(self.module, "file_lock", side_effect=RuntimeError("fixture")), \
                contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(self.module.main(["--hook"]), 0)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(error.getvalue(), "")

    def test_worker_records_results_silently(self):
        path = self.guid(1)
        path.write_bytes(b"Cr24")
        self.age(path)
        today = self.module.datetime.date.today().isoformat()
        atomic_write_text(self.stamp, json.dumps({"last_run": today}))
        with mock.patch.object(sys, "platform", "win32"), mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.base)}), \
                contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(self.module.main(["--run-from-hook"]), 0)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(error.getvalue(), "")
        self.assertFalse(path.exists())
        stamp = json.loads(self.stamp.read_text(encoding="utf-8"))
        self.assertEqual(stamp["last_run"], today)
        self.assertEqual(stamp["last_result"]["removed_files"], 1)
        self.assertEqual(stamp["last_result"]["bytes_freed"], 4)
        self.assertIsNotNone(self.module.datetime.datetime.fromisoformat(stamp["finished"]).utcoffset())

    def test_non_windows_default_cli_reports_and_hook_is_silent(self):
        with mock.patch.object(sys, "platform", "linux"), mock.patch.object(sys, "stdin", io.StringIO()), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.module.main(["--hook"]), 0)
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(self.module.main([]), 0)
        self.assertEqual(output.getvalue(), "temp_sweep: Windows only, nothing to do\n")
        self.assertFalse(self.stamp.exists())


class CodexFirstGuardTests(HookCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(dir=REPO)
        cls.home = Path(cls.temporary.name).resolve()

    def payload(self, path=None, notebook=None, cwd="C:/work"):
        tool_input = {}
        if path is not None:
            tool_input["file_path"] = path
        if notebook is not None:
            tool_input["notebook_path"] = notebook
        return {"tool_name": "Write", "cwd": cwd, "tool_input": tool_input}

    def setUp(self):
        marker = self.home / ".claude" / "direct-edit-ok"
        if marker.exists():
            marker.unlink()

    def test_python_is_blocked(self):
        result = self.run_hook("codex_first_guard.py", self.payload("C:/work/main.py"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("Codex-first", result.stderr)

    def test_markdown_is_allowed(self):
        result = self.run_hook("codex_first_guard.py", self.payload("C:/work/readme.md"))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")

    def test_extended_blocked_paths(self):
        for name in ("run.ps1", "config.yml", "pyproject.toml", "Dockerfile", "Dockerfile.dev"):
            with self.subTest(name=name):
                result = self.run_hook(
                    "codex_first_guard.py", self.payload(f"C:/work/{name}")
                )
                self.assertEqual(result.returncode, 2)

    def test_exempt_paths(self):
        for path in (
            "C:/work/.claude/hooks/a.py",
            "C:\\Users\\a\\AppData\\Local\\Temp\\a.py",
        ):
            with self.subTest(path=path):
                result = self.run_hook("codex_first_guard.py", self.payload(path))
                self.assertEqual(result.returncode, 0)

    def test_project_tmp_directory_is_blocked(self):
        result = self.run_hook(
            "codex_first_guard.py", self.payload("F:/proj/tmp/x.py")
        )
        self.assertEqual(result.returncode, 2)

    def test_codex_first_scratch_paths_are_allowed(self):
        for path in (
            "F:/proj/.scratch/auto/goal-check.sh",
            "C:\\work\\.scratch\\probe.py",
            "/home/u/repo/.scratch/2026-11-03/x.py",
            "F:/proj/.SCRATCH/x.py",
            ".scratch/x.py",
        ):
            with self.subTest(path=path):
                result = self.run_hook(
                    "codex_first_guard.py", self.payload(path, cwd=str(self.home))
                )
                self.assertEqual(result.returncode, 0)

    def test_codex_first_other_source_paths_stay_blocked(self):
        for path in (
            "F:/proj/scratch/x.py",
            "F:/proj/.scratchy/x.py",
            "F:/proj/my.scratch/x.py",
            "F:/proj/src/x.py",
            "F:/repo/src/.scratch/../app.py",
        ):
            with self.subTest(path=path):
                result = self.run_hook("codex_first_guard.py", self.payload(path))
                self.assertEqual(result.returncode, 2)

    def test_codex_first_existing_scratch_scripts_are_allowed(self):
        directory = self.home / "proj" / ".scratch" / "auto"
        directory.mkdir(parents=True)
        (self.home / "proj" / ".git").mkdir()
        result = self.run_hook(
            "codex_first_guard.py",
            self.payload(".scratch/auto/goal-check.sh", cwd=str(self.home / "proj")),
        )
        self.assertEqual(result.returncode, 0)

    def test_codex_first_scratch_worktree_and_clone_sources_are_blocked(self):
        scratch = self.home / "proj" / ".scratch"
        worktree = scratch / "wt-x"
        (worktree / "src").mkdir(parents=True)
        (worktree / ".git").write_text(
            "gitdir: ../../.git/worktrees/wt-x\n", encoding="utf-8"
        )
        (scratch / "clone" / ".git").mkdir(parents=True)
        for path in ("proj/.scratch/wt-x/src/x.py", "proj/.scratch/clone/a.py"):
            with self.subTest(path=path):
                result = self.run_hook(
                    "codex_first_guard.py", self.payload(path, cwd=str(self.home))
                )
                self.assertEqual(result.returncode, 2)

    def test_codex_first_scratch_worktree_in_temp_is_blocked(self):
        directory = self.home
        if not re.search(r"AppData/Local/Temp(?:/|$)", directory.as_posix(), re.I):
            directory = directory / "AppData" / "Local" / "Temp"
        worktree = directory / "proj" / ".scratch" / "wt-x"
        (worktree / "src").mkdir(parents=True, exist_ok=True)
        (worktree / ".git").write_text(
            "gitdir: ../../.git/worktrees/wt-x\n", encoding="utf-8"
        )
        result = self.run_hook(
            "codex_first_guard.py", self.payload((worktree / "src" / "x.py").as_posix())
        )
        self.assertEqual(result.returncode, 2)

    def test_codex_first_scratch_inside_worktree_is_allowed(self):
        worktree = self.home / "proj" / ".scratch" / "wt-x"
        (worktree / ".scratch").mkdir(parents=True)
        (worktree / ".git").write_text(
            "gitdir: ../../.git/worktrees/wt-x\n", encoding="utf-8"
        )
        result = self.run_hook(
            "codex_first_guard.py",
            self.payload(".scratch/probe.py", cwd=str(worktree)),
        )
        self.assertEqual(result.returncode, 0)

    def test_codex_first_scratch_probe_errors_are_blocked(self):
        from codex_first_guard import main

        payload = self.payload("proj/.scratch/auto/probe.py", cwd=str(self.home))
        with mock.patch("codex_first_guard.Path.exists", side_effect=OSError("unavailable")), mock.patch("codex_first_guard.read_payload", return_value=payload):
            with mock.patch("codex_first_guard.hooks_home", return_value=self.home), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(), 2)

    def test_posix_tmp_root_is_allowed(self):
        result = self.run_hook(
            "codex_first_guard.py", self.payload("/tmp/scratch/x.py")
        )
        self.assertEqual(result.returncode, 0)

    def test_notebook_path_is_blocked(self):
        result = self.run_hook(
            "codex_first_guard.py", self.payload(notebook="C:/work/book.ipynb")
        )
        self.assertEqual(result.returncode, 2)

    def test_fresh_marker_allows_and_logs(self):
        marker = self.home / ".claude" / "direct-edit-ok"
        marker.parent.mkdir(parents=True)
        marker.write_text("named test exception\n", encoding="utf-8")
        result = self.run_hook("codex_first_guard.py", self.payload("C:/work/main.py"))
        self.assertEqual(result.returncode, 0)
        log = self.home / ".claude" / "direct-edit-log.jsonl"
        lines = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["marker"], "named test exception")

    def test_fresh_marker_with_utf8_bom_allows_and_logs(self):
        marker = self.home / ".claude" / "direct-edit-ok"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_bytes(b"\xef\xbb\xbftrivial: one line")
        result = self.run_hook("codex_first_guard.py", self.payload("C:/work/main.py"))
        self.assertEqual(result.returncode, 0)
        log = self.home / ".claude" / "direct-edit-log.jsonl"
        lines = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(lines[-1])["marker"], "trivial: one line")

    def test_fresh_marker_without_utf8_bom_allows_and_logs(self):
        marker = self.home / ".claude" / "direct-edit-ok"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_bytes(b"trivial: one line")
        result = self.run_hook("codex_first_guard.py", self.payload("C:/work/main.py"))
        self.assertEqual(result.returncode, 0)
        log = self.home / ".claude" / "direct-edit-log.jsonl"
        lines = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(lines[-1])["marker"], "trivial: one line")

    def test_stale_marker_blocks(self):
        marker = self.home / ".claude" / "direct-edit-ok"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("old exception", encoding="utf-8")
        old = time.time() - 31 * 60
        os.utime(marker, (old, old))
        result = self.run_hook("codex_first_guard.py", self.payload("C:/work/main.py"))
        self.assertEqual(result.returncode, 2)

    def test_invalid_inputs_allow(self):
        for raw in ("", "not json"):
            with self.subTest(raw=raw):
                result = self.run_hook("codex_first_guard.py", raw=raw)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")


class DestructiveGuardTests(HookCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(dir=REPO)
        cls.home = Path(cls.temporary.name).resolve()

    def setUp(self):
        self.fixture = tempfile.TemporaryDirectory(dir=REPO)
        self.addCleanup(self.fixture.cleanup)
        self.base = Path(self.fixture.name).resolve()
        environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        environment.update(
            HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / ".config"),
            GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(self.home / ".gitconfig"),
            GIT_TERMINAL_PROMPT="0", DESTRUCTIVE_GUARD_TEMP_ROOTS="",
        )
        patcher = mock.patch.dict(os.environ, environment, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def payload(self, command, tool="Bash", cwd=None):
        return {"tool_name": tool, "cwd": str(cwd or self.base), "tool_input": {"command": command}}

    def invoke(self, command, tool="Bash", cwd=None, temp_roots=""):
        with mock.patch.dict(os.environ):
            if temp_roots is None:
                os.environ.pop("DESTRUCTIVE_GUARD_TEMP_ROOTS", None)
            else:
                os.environ["DESTRUCTIVE_GUARD_TEMP_ROOTS"] = temp_roots
            return self.run_hook("destructive_guard.py", self.payload(command, tool, cwd))

    def files(self, name="build", count=3):
        directory = self.base / name
        directory.mkdir(parents=True, exist_ok=True)
        for index in range(count):
            (directory / f"file{index}.txt").write_text("fixture\n", encoding="utf-8")
        return directory

    def assert_allowed(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")

    def assert_count(self, result, kind, count):
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn(f"confirm-{kind}={count}", result.stderr)

    def git(self, *arguments, cwd=None):
        result = subprocess.run(
            ["git", "-C", str(cwd or self.base), *arguments],
            capture_output=True, text=True, timeout=scaled(10), check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def init_repo(self, cwd=None):
        self.git("init", "-q", "-b", "main", cwd=cwd)
        self.git("config", "user.name", "Test", cwd=cwd)
        self.git("config", "user.email", "test@example.invalid", cwd=cwd)
        self.git("config", "core.hooksPath", "", cwd=cwd)
        self.commit("initial", cwd=cwd)

    def commit(self, content, cwd=None):
        cwd = cwd or self.base
        (cwd / "tracked.txt").write_text(content + "\n", encoding="utf-8")
        self.git("add", "tracked.txt", cwd=cwd)
        self.git("commit", "-qm", content, cwd=cwd)

    def test_non_destructive_and_non_shell_tools_pass(self):
        self.assert_allowed(self.invoke("echo ready"))
        self.assert_allowed(self.invoke("rm -rf build", tool="Read"))
        self.assert_allowed(self.invoke("rm build"))
        self.assert_allowed(self.invoke("git status"))

    def test_invalid_inputs_pass(self):
        for payload in ({}, {"tool_name": "Bash", "tool_input": []}, self.payload(""), self.payload(None)):
            with self.subTest(payload=payload):
                self.assert_allowed(self.run_hook("destructive_guard.py", payload))
        self.assert_allowed(self.run_hook("destructive_guard.py", raw="not json"))

    def test_recursive_delete_requires_exact_count(self):
        directory = self.files()
        result = self.invoke("rm -rf build")
        self.assert_count(result, "delete", 3)
        self.assertIn(directory.as_posix(), result.stderr)
        self.assertIn("3 files under", result.stderr)
        self.assert_allowed(self.invoke("rm -rf build # confirm-delete=3"))
        result = self.invoke("rm -rf build # confirm-delete=2")
        self.assert_count(result, "delete", 3)
        self.assertIn("confirm-delete=2 does not match the measured 3", result.stderr)
        self.assertEqual(len(list(directory.iterdir())), 3)

    def test_powershell_delete_after_here_string_with_odd_quotes(self):
        directory = self.files("alpha", count=2)
        for command in (
            "$m = @'\nit's fine\n'@; Remove-Item -Recurse -Force alpha",
            '$m = @"\nsay "hi\n"@; Remove-Item -Recurse -Force alpha',
        ):
            with self.subTest(command=command):
                result = self.invoke(command, "PowerShell")
                self.assert_count(result, "delete", 2)
                self.assertIn(f"2 files under {directory.as_posix()}", result.stderr)

    def test_powershell_nested_delete_in_here_string_with_odd_quotes(self):
        self.files("alpha", count=2)
        command = 'pwsh -Command @"\nsay "hi\nRemove-Item -Recurse -Force alpha\n"@'
        result = self.invoke(command, "PowerShell")
        self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
        self.assertIn("confirm-delete=", result.stderr)

    def test_powershell_delete_after_nested_here_string_with_odd_quotes(self):
        self.files("alpha", count=2)
        command = 'pwsh -Command @"\nsay "hi\n"@; Remove-Item -Recurse -Force alpha'
        self.assert_count(self.invoke(command, "PowerShell"), "delete", 2)

    def test_powershell_delete_text_in_write_output_here_string_with_odd_quotes(self):
        self.files("alpha", count=2)
        command = 'Write-Output @"\nsay "hi\nRemove-Item -Recurse -Force alpha\n"@'
        self.assert_allowed(self.invoke(command, "PowerShell"))

    def test_powershell_expandable_here_string_closer_inside_substitution(self):
        self.init_repo()
        (self.base / "tracked.txt").write_text("modified\n", encoding="utf-8")
        self.files("alpha", count=2)
        for action, kind in (
            ("Remove-Item -Recurse -Force alpha", "delete"),
            ("git reset --hard", "discard"),
        ):
            with self.subTest(action=action):
                command = f"""@"\n$(Get-Date; '\n"@\n'; {action})\n"@"""
                self.assert_count(self.invoke(command, "PowerShell"), kind, "unmeasured")

    def test_powershell_expandable_here_string_with_substitution_and_odd_quotes(self):
        self.files("alpha", count=2)
        command = '$m = @"\ncost is $5 and $(Get-Date) says "now\n"@; Remove-Item -Recurse -Force alpha'
        self.assert_allowed(self.invoke(command, "PowerShell"))

    def test_powershell_here_string_body_verdicts(self):
        self.init_repo()
        self.commit("next")
        (self.base / "tracked.txt").write_text("modified\n", encoding="utf-8")
        self.files("alpha", count=2)
        for command in (
            "$m = @'\nrm -rf alpha\n'@; Write-Output $m",
            "$m = @'\nRemove-Item -Recurse -Force alpha\n'@; Write-Output $m",
            "git commit -q -m @'\nfix\n\ngit reset --hard HEAD~1\n'@",
            '$m = @"\ngit clean -fdx\n"@; Write-Output $m',
        ):
            with self.subTest(command=command):
                self.assert_allowed(self.invoke(command, "PowerShell"))
        for command, kind in (
            ('$m = @"\n$(Remove-Item -Recurse -Force alpha)\n"@', "delete"),
            ('git commit -m @"\n$(git reset --hard)\n"@', "discard"),
            ("pwsh -Command @'\nRemove-Item -Recurse -Force alpha\n'@", "delete"),
            ("cmd /c pwsh -c @'\nRemove-Item -Recurse -Force alpha\n'@", "delete"),
        ):
            with self.subTest(command=command):
                self.assert_count(self.invoke(command, "PowerShell"), kind, "unmeasured")

    def test_powershell_here_string_fallback_verdicts(self):
        self.init_repo()
        (self.base / "tracked.txt").write_text("modified\n", encoding="utf-8")
        self.files("alpha", count=2)
        for command in (
            "Write-Output a@'\nx'; Remove-Item -Recurse -Force alpha",
            "Write-Output a=@'\n'\nRemove-Item -Recurse -Force alpha",
        ):
            with self.subTest(command=command):
                self.assert_count(self.invoke(command, "PowerShell"), "delete", 2)
        for command in (
            "$m =@'\nit's\n'@; Remove-Item -Recurse -Force alpha",
            "@'\nx\ngit reset --hard",
        ):
            with self.subTest(command=command):
                self.assert_allowed(self.invoke(command, "PowerShell"))
        self.assert_count(self.invoke("@'\nx\n '@\ngit reset --hard", "PowerShell"), "discard", 1)

    def test_powershell_delete_after_or_around_block_comment(self):
        directory = self.files("alpha", count=2)
        delete = "Remove-Item -Recurse -Force alpha"
        for command in (
            f"<# it's a note #>\n{delete}",
            f"<# it's #>; {delete}",
            f'<# say "hi #>\n{delete}',
            f"<#\none ' quote\n#>\n{delete}",
            f"<#\r\none ' quote\r\n#>\r\n{delete}",
            f"Write-Output x <# it's #>; {delete}",
            f"<# note #> {delete}",
            "Remove-Item <# it's #> -Recurse -Force alpha",
            "Remove-Item -Recurse <#\nnote\n#> -Force alpha",
            f"Write-Output x;<# it's #> {delete}",
            f"<# $(it's #>\n{delete}",
            f"<# a <# b #> {delete}",
        ):
            with self.subTest(command=command):
                result = self.invoke(command, "PowerShell")
                self.assert_count(result, "delete", 2)
                self.assertIn(f"2 files under {directory.as_posix()}", result.stderr)

    def test_powershell_delete_text_in_block_comment(self):
        self.files("alpha", count=2)
        delete = "Remove-Item -Recurse -Force alpha"
        for command in (
            f"<# {delete} #>\nWrite-Output ok",
            f"<#\n{delete}\n#>\nWrite-Output ok",
            f"<# $({delete}) #>\nWrite-Output ok",
        ):
            with self.subTest(command=command):
                self.assert_allowed(self.invoke(command, "PowerShell"))

    def test_powershell_block_comment_confirmation_verdicts(self):
        self.files("alpha", count=2)
        delete = "Remove-Item -Recurse -Force alpha"
        self.assert_allowed(self.invoke(f"{delete} <# note #> # confirm-delete=2", "PowerShell"))
        self.assert_count(self.invoke(f"{delete} <# confirm-delete=2 #>", "PowerShell"), "delete", 2)

    def test_powershell_block_comment_fallback_verdicts(self):
        directory = self.files("alpha", count=2)
        delete = "Remove-Item -Recurse -Force alpha"
        for command in (
            f"Write-Output a<# it's #>; {delete}",
            f"Write-Output a=<# it's #>; {delete}",
            f"Write-Output a`;<# it's #>; {delete}",
            f"Write-Output 'a'<# it's #>; {delete}",
            f"<# it's\n{delete}",
        ):
            with self.subTest(command=command):
                self.assert_allowed(self.invoke(command, "PowerShell"))
        for command in (
            f'Write-Output "<# x"; {delete} #>',
            f"Write-Output '<# x'; {delete} #>",
            f"$m = @'\n<# it's\n'@; {delete} #>",
            f"# see <# note\n{delete}\n#>",
        ):
            with self.subTest(command=command):
                result = self.invoke(command, "PowerShell")
                self.assert_count(result, "delete", 2)
                self.assertIn(f"2 files under {directory.as_posix()}", result.stderr)
        for command in (
            f"<#> {delete}",
            f'Write-Output "$(Write-Output "a" "<# b" ; {delete} ; "#>")"',
        ):
            with self.subTest(command=command):
                self.assert_count(self.invoke(command, "PowerShell"), "delete", "unmeasured")

    def test_bash_block_comment_like_delete_verdict(self):
        self.files("alpha", count=2)
        self.assert_allowed(self.invoke("echo hi <# it's #>; rm -rf alpha"))

    def test_wrappers_and_assignments_keep_destructive_counts(self):
        self.files()
        self.init_repo()
        path = self.base / "file"
        path.write_text("initial\n", encoding="utf-8")
        self.git("add", "file")
        self.git("commit", "-qm", "add file")
        path.write_text("modified\n", encoding="utf-8")
        long_flag = "-" * 2
        checkout = f"git checkout {long_flag} file"
        reset = f"git reset {long_flag}hard"
        for bare, wrapped_commands, tool, kind, count in (
            ("rm -rf build", (
                "timeout 30 rm -rf build",
                "timeout -k 5 30 rm -rf build",
                "if rm -rf build; then echo ok; fi",
                "while rm -rf build; do break; done",
                "until rm -rf build; do break; done",
            ), "Bash", "delete", 3),
            (checkout, (f"timeout 30 {checkout}",), "Bash", "discard", 1),
            (reset, (f"timeout 30 {reset}",), "Bash", "discard", 1),
            ("Remove-Item -Recurse build", ("$r = Remove-Item -Recurse build",), "PowerShell", "delete", 3),
        ):
            for command in (bare, *wrapped_commands):
                with self.subTest(command=command):
                    self.assert_count(self.invoke(command, tool=tool), kind, count)
        for command in ("timeout 30 git status", "if git status; then echo ok; fi"):
            with self.subTest(command=command):
                self.assert_allowed(self.invoke(command))

    def test_bash_case_arms_keep_destructive_counts(self):
        self.files()
        for label in ("a)", "a )"):
            with self.subTest(label=label):
                self.assert_count(self.invoke(f"case $x in {label} rm -rf build ;; esac"), "delete", 3)
        self.assert_allowed(self.invoke("case $x in a) echo ok ;; esac"))

    def test_powershell_blocks_keep_destructive_counts(self):
        self.files()
        bare = "Remove-Item -Recurse build"
        self.assert_count(self.invoke(bare, tool="PowerShell"), "delete", 3)
        for clause in (
            "if (Test-Path build)", "while (Test-Path build)", "elseif (Test-Path build)",
            "foreach ($f in $files)", 'if (Test-Path (Join-Path $root "fixture)"))',
            "for ($i = 0; $i -lt 1; $i++)", "until (Test-Path build)", "switch ($x)",
            "if ($false) { Write-Output ok; } elseif (Test-Path build)",
            "else", "do", "try", "catch", "finally",
        ):
            with self.subTest(clause=clause):
                self.assert_count(self.invoke(f"{clause} {{ {bare} }}", tool="PowerShell"), "delete", 3)
        self.assert_allowed(self.invoke("if (Test-Path build) { Get-ChildItem build }", tool="PowerShell"))

    def test_wrapper_probe_commands(self):
        self.files()
        for tool, command, count in (
            ("Bash", "rm -rf build", 3),
            ("Bash", "timeout 30 rm -rf build", 3),
            ("Bash", "timeout -k 5 30 rm -rf build", 3),
            ("Bash", "if rm -rf build; then echo ok; fi", 3),
            ("Bash", "while rm -rf build; do break; done", 3),
            ("Bash", "until rm -rf build; do break; done", 3),
            ("Bash", "case $x in a) rm -rf build ;; esac", 3),
            ("Bash", "echo build | xargs rm -rf", "unmeasured"),
            ("Bash", "cat > notes.txt <<'EOF'\nrm -rf build\nEOF", 3),
            ("PowerShell", "Remove-Item -Recurse build", 3),
            ("PowerShell", "if (Test-Path build) { Remove-Item -Recurse build }", 3),
            ("PowerShell", "foreach ($f in $files) { Remove-Item -Recurse build }", 3),
            ("PowerShell", "while ($true) { Remove-Item -Recurse build; break }", 3),
            ("PowerShell", "$r = Remove-Item -Recurse build", 3),
            ("PowerShell", "try { Remove-Item -Recurse build } catch { }", 3),
            ("PowerShell", "if ($x) { echo a } else { Remove-Item -Recurse build }", 3),
            ("PowerShell", "if (Test-Path build) { Remove-Item -Recurse build } else { echo ok }", 3),
            ("PowerShell", "try { echo a } catch { Remove-Item -Recurse build }", 3),
            ("PowerShell", "if(Test-Path build){Remove-Item -Recurse build}", 3),
            ("PowerShell", "if ($ok) {Remove-Item -Recurse build}", 3),
            ("PowerShell", """if ("a" -match '(') { echo x }\nRemove-Item -Recurse build""", 3),
            ("PowerShell", "Get-ChildItem | ForEach-Object { Remove-Item -Recurse build }", 3),
            ("PowerShell", "Get-ChildItem | Where-Object { Remove-Item -Recurse build }", 3),
            ("PowerShell", "& { Remove-Item -Recurse build }", 3),
            ("PowerShell", "Invoke-Command -ScriptBlock { Remove-Item -Recurse build }", 3),
            ("Bash", "case $x in (a) rm -rf build ;; esac", 3),
            ("Bash", "case $x in a)rm -rf build ;; esac", 3),
            ("Bash", "{ rm -rf build; }", 3),
            ("Bash", "(cd . && rm -rf build)", 3),
            ("Bash", "f() { rm -rf build; }; f", 3),
            ("Bash", "function f { rm -rf build; }; f", 3),
        ):
            with self.subTest(tool=tool, command=command):
                self.assert_count(self.invoke(command, tool=tool), "delete", count)
        for tool, command in (
            ("Bash", "case $x in a) echo ok ;; esac"),
            ("Bash", "timeout 30 git status"),
            ("Bash", "if git status; then echo ok; fi"),
            ("Bash", "echo 'rm -rf build'"),
            ("PowerShell", "if (Test-Path build) { Get-ChildItem build }"),
            ("PowerShell", "$n = (Get-ChildItem build).Count"),
        ):
            with self.subTest(tool=tool, command=command):
                self.assert_allowed(self.invoke(command, tool=tool))

    def test_unread_destructive_occurrences_require_confirmation(self):
        self.files()
        flag = "-" * 2
        for tool, command, kind in (
            ("Bash", "coproc rm -rf build", "delete"),
            ("Bash", r"coproc \rm -rf build", "delete"),
            ("Bash", "rm -rf build; coproc rm -rf build", "delete"),
            ("Bash", "echo $(coproc rm -rf build; true)", "delete"),
            ("Bash", 'echo "$(coproc rm -rf build)"', "delete"),
            ("PowerShell", "Start-Job Remove-Item -Recurse build", "delete"),
            ("Bash", "coproc git clean -fd", "delete"),
            ("Bash", f"coproc git reset {flag}hard", "discard"),
            ("Bash", f"(coproc git reset {flag}hard)", "discard"),
            ("Bash", f"echo $(git reset {flag}hard)", "discard"),
            ("Bash", f"coproc git checkout {flag} file", "discard"),
            ("Bash", "coproc git restore file", "discard"),
            ("Bash", "coproc git stash drop", "drop"),
            ("Bash", "coproc git stash clear", "drop"),
            ("Bash", "coproc git branch -f fixture", "drop"),
            ("Bash", 'coproc git -C "$main" branch -D "$br" 2>&1', "drop"),
            ("Bash", f"coproc git push {flag}force origin main", "overwrite"),
            ("Bash", f"coproc git push {flag}delete origin fixture", "drop"),
            ("Bash", f"coproc git push {flag}prune origin", "drop"),
        ):
            with self.subTest(tool=tool, command=command):
                result = self.invoke(command, tool=tool)
                self.assert_count(result, kind, "unmeasured")
                self.assertIn("not at a command position the guard can read", result.stderr)
        for command in (
            'coproc git -C "$main" branch -d "$br" 2>&1',
            "coproc git branch -d fixture",
            f"git rm -r {flag}cached build", "docker rm -f name", "npm rm left-pad",
            f'"fixture tools/git.exe" rm -r {flag}cached build', f"git -C . rm -r {flag}cached build",
            "echo rm -rf build", 'grep -rn "rm -rf" docs', "which rm",
        ):
            with self.subTest(command=command):
                self.assert_allowed(self.invoke(command))

    def test_net_skips_document_heredocs_only(self):
        self.files()
        flag = "-" * 2
        for body, kind in (
            ("coproc rm -rf build", "delete"),
            (f"Refer to git checkout FETCH_HEAD {flag} file in the notes.", "discard"),
            ("echo $(coproc rm -rf build)", "delete"),
        ):
            for consumer in ("cat > notes.md", "tee notes.md", "bash", "psql"):
                with self.subTest(consumer=consumer, body=body):
                    result = self.invoke(f"{consumer} <<'EOF'\n{body}\nEOF")
                    if consumer.startswith(("cat", "tee")):
                        self.assert_allowed(result)
                    else:
                        self.assert_count(result, kind, "unmeasured")
        command = "tee notes.md <<'DOC'; bash <<'CODE'\ncoproc git restore file\nDOC\ncoproc rm -rf build\nCODE"
        result = self.invoke(command)
        self.assert_count(result, "delete", "unmeasured")
        self.assertNotIn("confirm-discard", result.stderr)
        self.assert_count(self.invoke("cat <<'EOF'\nrm -rf build\nEOF"), "delete", 3)

    def test_net_reads_piped_heredocs_and_document_expansions(self):
        self.files()
        for command in (
            "cat <<'EOF' | bash\ncoproc rm -rf build\nEOF",
            "tee notes.md <<'EOF' | bash\ncoproc rm -rf build\nEOF",
            "cat > f <<EOF\n$(coproc rm -rf build)\nEOF",
            "cat > f <<EOF\n'$(coproc rm -rf build)'\nEOF",
            "tee -a notes.md <<EOF\n`coproc rm -rf build`\nEOF",
            "cat <<'EOF'\ncoproc rm -rf build\nEOF",
            "tee -a <<'EOF'\ncoproc rm -rf build\nEOF",
        ):
            with self.subTest(command=command):
                self.assert_count(self.invoke(command), "delete", "unmeasured")
        for command in (
            "cat > notes.md <<'EOF'\ncoproc rm -rf build\nEOF",
            "cat > notes.md <<'EOF'\n$(coproc rm -rf build)\nEOF",
            "cat > notes.md <<EOF\n\\$(coproc rm -rf build)\nEOF",
            f"cat >> notes.md <<EOF\nSee git checkout FETCH_HEAD {'-' * 2} file in the notes.\nEOF",
        ):
            with self.subTest(command=command):
                self.assert_allowed(self.invoke(command))

    def test_unterminated_heredocs_keep_existing_delete_counts(self):
        self.files()
        tail = " <<'EOF'\ncoproc rm -rf build"
        self.assert_allowed(self.invoke("cat > note.md" + tail))
        self.assert_count(self.invoke("bash" + tail), "delete", "unmeasured")

    def test_net_scopes_rm_subcommands_to_their_host(self):
        self.files()
        for command in (
            f"aws s3 rm s3://bucket/key {'-' * 2}recursive",
            f"sudo aws s3 rm s3://bucket/key {'-' * 2}recursive",
            "gsutil rm -r gs://bucket/path",
            "docker image rm -f name",
            "gcloud storage rm -r gs://b/p",
            "databricks fs rm -r dbfs:/x",
        ):
            with self.subTest(command=command):
                self.assert_allowed(self.invoke(command))
        for command in ("coproc rm -rf build", "aws s3 ls <(coproc rm -rf build)"):
            with self.subTest(command=command):
                self.assert_count(self.invoke(command), "delete", "unmeasured")

    def test_missing_and_explicit_temp_targets_pass(self):
        self.assert_allowed(self.invoke("rm -rf missing"))
        root = self.files("temp", 1)
        target = self.files("temp/session", 1)
        command = f'rm -rf "{target.as_posix()}"'
        self.assert_count(self.invoke(command), "delete", 1)
        self.assert_allowed(self.invoke(command, temp_roots=str(root)))

    def test_default_temp_roots_in_process(self):
        from destructive_guard import is_temp

        root = Path(tempfile.gettempdir())
        home = Path(self.base.anchor) / "nonexistent-guard-home"
        with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
            os.environ.pop("DESTRUCTIVE_GUARD_TEMP_ROOTS", None)
            self.assertTrue(is_temp(str(root / "session" / "x")))
            self.assertFalse(is_temp(str(root)))
            self.assertFalse(is_temp(str(root / "claude")))
            self.assertTrue(is_temp(str(root / "claude" / "session" / "x")))

    def test_default_temp_roots_subprocess(self):
        directory = Path(tempfile.mkdtemp(prefix=TEST_TEMP_PREFIX))
        self.addCleanup(shutil.rmtree, directory)
        for index in range(3):
            (directory / f"file{index}.txt").write_text("fixture\n", encoding="utf-8")
        command = f'rm -rf "{directory.as_posix()}"'
        home = Path(self.base.anchor) / "nonexistent-guard-home"
        with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
            self.assert_allowed(self.invoke(command, temp_roots=None))

    @unittest.skipUnless(os.name == "nt", "Windows paths require Windows")
    def test_default_temp_roots_exclude_drive_local_tmp(self):
        from destructive_guard import is_temp

        root = Path(tempfile.gettempdir())
        home = Path(self.base.anchor) / "nonexistent-guard-home"
        with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}), contextlib.chdir(root):
            os.environ.pop("DESTRUCTIVE_GUARD_TEMP_ROOTS", None)
            self.assertFalse(is_temp(str(Path(root.anchor) / "tmp" / "x")))

    def test_default_temp_roots_reject_home_and_ancestors(self):
        from destructive_guard import is_temp

        local = self.base / "local"
        for home in (local / "Temp", local / "Temp" / "home"):
            home.mkdir(parents=True, exist_ok=True)
            environment = {
                "HOME": str(home), "USERPROFILE": str(home), "LOCALAPPDATA": str(local),
                "TMP": str(home), "TEMP": str(home), "TMPDIR": str(home),
            }
            with self.subTest(home=home), mock.patch.dict(os.environ, environment), mock.patch("tempfile.tempdir", None):
                os.environ.pop("DESTRUCTIVE_GUARD_TEMP_ROOTS", None)
                self.assertEqual(os.path.normcase(tempfile.gettempdir()), os.path.normcase(str(home)))
                self.assertFalse(is_temp(str(home / "session" / "x")))

    def test_temp_override_rejected_entries(self):
        from destructive_guard import is_temp

        home = self.base / "profile" / "home"
        environment = {"HOME": str(home), "USERPROFILE": str(home)}
        default_target = Path(tempfile.gettempdir()) / "session" / "x"
        entries = ("/", self.base.anchor, str(home), str(home.parent), ".", "relative/dir", "   ")
        if os.name == "nt":
            entries += (str(home).swapcase(), str(home.parent).swapcase())
        with mock.patch.dict(os.environ, environment):
            for entry in entries:
                with self.subTest(entry=entry), mock.patch.dict(os.environ, {"DESTRUCTIVE_GUARD_TEMP_ROOTS": entry}):
                    target = Path(os.path.realpath(entry.strip() or ".")) / "session" / "x"
                    self.assertFalse(is_temp(str(target)))
                    self.assertFalse(is_temp(str(default_target)))

    def test_temp_override_mixed_list(self):
        from destructive_guard import is_temp

        home = self.base / "profile"
        root = self.base / "profile-other"
        temp_roots = os.pathsep.join(("", f" {root} ", self.base.anchor, "   "))
        with mock.patch.dict(os.environ, {
            "HOME": str(home), "USERPROFILE": str(home), "DESTRUCTIVE_GUARD_TEMP_ROOTS": temp_roots,
        }):
            self.assertTrue(is_temp(str(root / "session" / "x")))
            self.assertFalse(is_temp(str(self.base / "elsewhere" / "x")))
            self.assertFalse(is_temp(str(Path(tempfile.gettempdir()) / "session" / "x")))

    def test_empty_temp_override_disables_exemption(self):
        from destructive_guard import is_temp

        with mock.patch.dict(os.environ, {"DESTRUCTIVE_GUARD_TEMP_ROOTS": ""}):
            self.assertFalse(is_temp(str(self.base / "session" / "x")))
            self.assertFalse(is_temp(str(Path(tempfile.gettempdir()) / "session" / "x")))

    @unittest.skipUnless(os.name == "nt", "Windows paths require Windows")
    def test_powershell_unquoted_windows_paths_require_count(self):
        directory = self.files(".scratch/probe/build", 4)
        for prefix in ("Remove-Item -Recurse -Force", "rm -r"):
            with self.subTest(prefix=prefix):
                command = f"{prefix} {directory}"
                result = self.invoke(command, tool="PowerShell")
                self.assert_count(result, "delete", 4)
                self.assertIn(directory.as_posix(), result.stderr)
                self.assert_allowed(self.invoke(command + " # confirm-delete=4", tool="PowerShell"))
        self.assertEqual(len(list(directory.iterdir())), 4)

    @unittest.skipUnless(os.name == "nt", "Windows paths require Windows")
    def test_powershell_quoted_windows_paths_require_count(self):
        directory = self.files(".scratch/probe/build with spaces", 4)
        for quote in ("'", '"'):
            with self.subTest(quote=quote):
                command = f"Remove-Item -Recurse -Force {quote}{directory}{quote}"
                self.assert_count(self.invoke(command, tool="PowerShell"), "delete", 4)
                self.assert_allowed(self.invoke(command + " # confirm-delete=4", tool="PowerShell"))

    @unittest.skipUnless(os.name == "nt", "Windows paths require Windows")
    def test_powershell_backslash_does_not_escape_segment_boundary(self):
        directory = self.files(".scratch/probe/build", 4)
        self.files("extra", 2)
        command = f'Remove-Item -Recurse "{directory}\\"; Remove-Item -Recurse extra'
        self.assert_count(self.invoke(command, tool="PowerShell"), "delete", 6)
        self.assert_allowed(self.invoke(command + " # confirm-delete=6", tool="PowerShell"))

    @unittest.skipUnless(os.name == "nt", "Windows paths require Windows")
    def test_bash_unquoted_windows_path_uses_existing_literal_path(self):
        directory = self.files(".scratch/probe/build", 4)
        command = f"rm -rf {directory}"
        self.assert_count(self.invoke(command), "delete", 4)
        self.assert_allowed(self.invoke(command + " # confirm-delete=4"))
        self.assertEqual(len(list(directory.iterdir())), 4)

    @unittest.skipUnless(os.name == "nt", "Windows paths require Windows")
    def test_bash_existing_posix_target_takes_precedence(self):
        self.files("one/build", 4)
        self.files("onebuild", 2)
        command = r"rm -rf one\build"
        self.assert_count(self.invoke(command), "delete", 2)
        self.assert_allowed(self.invoke(command + " # confirm-delete=2"))

    def test_segment_escape_character_depends_on_tool(self):
        from destructive_guard import segments

        command = r"rm -r build\; rm -r extra"
        self.assertEqual(list(segments(command, "PowerShell")), ["rm -r build\\", "rm -r extra"])
        self.assertEqual(list(segments(command, "Bash")), [command])
        command = "rm -r build`; rm -r extra"
        self.assertEqual(list(segments(command, "PowerShell")), [command])
        self.assertEqual(list(segments(command, "Bash")), ["rm -r build`", "rm -r extra"])

    def test_scratch_is_not_exempt(self):
        self.files(".scratch/build")
        self.assert_count(self.invoke("rm -rf .scratch/build"), "delete", 3)

    def test_recursive_delete_syntaxes(self):
        self.files()
        for command in (
            "Remove-Item -Recurse -Force build", "Remove-Item -Path build -Recurse",
            "Remove-Item -LiteralPath build -r", "ri -rec build", "rm --recursive build",
            "rm -R build", "del -Recurse build", "erase -Recurse build",
            "rd -Recurse build", "rmdir /s /q build", "rd /S /Q build",
        ):
            with self.subTest(command=command):
                tool = "Bash" if command in {"rm --recursive build", "rm -R build", "rmdir /s /q build", "rd /S /Q build"} else "PowerShell"
                self.assert_count(self.invoke(command, tool=tool), "delete", 3)

    def test_glob_and_comma_separated_targets(self):
        self.files("build-one", 1)
        self.files("build-two", 2)
        for command in (
            "rm -rf build-*", "Remove-Item -Path build-one,build-two -Recurse",
            "Remove-Item -LiteralPath:build-one,build-two -Recurse",
        ):
            with self.subTest(command=command):
                tool = "PowerShell" if command.startswith("Remove-Item") else "Bash"
                self.assert_count(self.invoke(command, tool=tool), "delete", 3)

    def test_bare_separator_and_quoted_separators(self):
        self.files("-build", 1)
        self.files("build; one", 2)
        self.assert_count(self.invoke("rm -rf -- -build"), "delete", 1)
        self.assert_count(self.invoke('rm -rf "build; one"'), "delete", 2)

    def test_segments_sum_and_ignore_comment_commands(self):
        self.files("one", 1)
        self.files("two", 2)
        for separator in (";", "&&", "||", "|", "\n"):
            with self.subTest(separator=separator):
                command = f"rm -rf one {separator} rm -rf two"
                self.assert_count(self.invoke(command), "delete", 3)
                self.assert_allowed(self.invoke(command + " # confirm-delete=3"))
        self.assert_allowed(self.invoke("echo ready # rm -rf one; rm -rf two"))
        self.assert_count(self.invoke("rm -rf one # ignored\nrm -rf two"), "delete", 3)

    def test_unresolved_targets_require_unmeasured(self):
        for target in ("$VAR", "%VAR%", "`value`", "$(pwd)"):
            with self.subTest(target=target):
                command = f"rm -rf '{target}'"
                self.assert_count(self.invoke(command), "delete", "unmeasured")
                self.assert_allowed(self.invoke(command + " # confirm-delete=unmeasured"))

    def test_cap_requires_capped_count(self):
        self.files()
        with mock.patch.dict(os.environ, {"DESTRUCTIVE_GUARD_CAP": "2"}):
            self.assert_count(self.invoke("rm -rf build"), "delete", "2+")
            self.assert_allowed(self.invoke("rm -rf build # confirm-delete=2+"))
            self.assert_count(self.invoke("rm -rf build '$VAR'"), "delete", "unmeasured")

    def test_nested_shells_without_command_flags_are_not_inspected(self):
        for shell in ("bash", "sh", "zsh", "powershell", "pwsh", "cmd"):
            with self.subTest(shell=shell):
                self.assert_allowed(self.invoke(f'{shell} "rm -rf $VAR"'))
        self.assert_allowed(self.invoke("ssh acme echo ready"))
        self.assert_allowed(self.invoke("wsl echo ready"))

    def test_git_clean_requires_untracked_path_count(self):
        self.init_repo()
        self.files("build", 2)
        command = "git clean -fd -- build/file0.txt build/file1.txt"
        self.assert_count(self.invoke(command), "delete", 2)
        self.assert_allowed(self.invoke(command + " # confirm-delete=2"))
        self.assert_allowed(self.invoke("git clean -n"))
        self.assert_allowed(self.invoke("git clean -fnd"))
        self.assertEqual(len(list((self.base / "build").iterdir())), 2)

    def test_powershell_nested_git_clean_with_here_string_main_verdicts(self):
        self.init_repo()
        self.files("alpha", count=2)
        for body in ('it\'s "x" # c ; | `', "it's"):
            with self.subTest(body=body):
                command = f"bash -c 'git clean -fd' @'\n{body}\n'@"
                self.assert_count(self.invoke(command, "PowerShell"), "delete", 1)

    def test_powershell_nested_git_clean_with_here_string_without_body_quotes(self):
        self.init_repo()
        self.files("alpha", count=2)
        command = "bash -c 'git clean -fd' @'\nx\n'@"
        self.assert_count(self.invoke(command, "PowerShell"), "delete", 1)

    def test_git_clean_honours_C_and_force_flag_groups(self):
        self.init_repo()
        (self.base / "one.txt").write_text("one", encoding="utf-8")
        (self.base / "two.txt").write_text("two", encoding="utf-8")
        command = f'git -C "{self.base.as_posix()}" clean -fd'
        self.assert_count(self.invoke(command, cwd=self.home), "delete", 2)
        self.assert_count(self.invoke("git clean --force"), "delete", 2)
        (self.base / "-name.txt").write_text("fixture", encoding="utf-8")
        self.assert_count(self.invoke("git clean -f -- -name.txt"), "delete", 1)

    def test_git_reset_requires_discard_count(self):
        self.init_repo()
        (self.base / "tracked.txt").write_text("modified\n", encoding="utf-8")
        command = "git reset --hard"
        self.assert_count(self.invoke(command), "discard", 1)
        self.assert_allowed(self.invoke(command + " # confirm-discard=1"))
        self.assertEqual((self.base / "tracked.txt").read_text(encoding="utf-8"), "modified\n")

    def test_git_reset_requires_drop_and_discard_counts(self):
        self.init_repo()
        self.commit("next")
        command = "git reset --hard HEAD~1"
        result = self.invoke(command)
        self.assert_count(result, "discard", 1)
        self.assert_count(result, "drop", 1)
        self.assert_count(self.invoke(command + " # confirm-discard=1"), "drop", 1)
        self.assert_allowed(self.invoke(command + " # confirm-discard=1 confirm-drop=1"))

    def test_git_reset_retained_commits_and_detached_head(self):
        self.init_repo()
        self.commit("next")
        self.git("branch", "retained")
        self.assert_allowed(self.invoke("git reset --hard HEAD~1 # confirm-discard=1"))
        self.git("checkout", "-q", "--detach")
        self.assert_allowed(self.invoke("git reset --hard HEAD~1 # confirm-discard=1"))

    def test_git_checkout_paths_require_discard_count(self):
        self.init_repo()
        command = "git checkout -- tracked.txt"
        self.assert_allowed(self.invoke(command))
        other = self.base / "other.txt"
        other.write_text("initial\n", encoding="utf-8")
        self.git("add", "other.txt")
        self.git("commit", "-qm", "other file")
        for path in (other, self.base / "tracked.txt"):
            path.write_text("modified\n", encoding="utf-8")
        result = self.invoke(command)
        self.assert_count(result, "discard", 1)
        self.assertIn("discards uncommitted changes in 1 tracked files", result.stderr)
        self.assert_allowed(self.invoke(command + " # confirm-discard=1"))
        for flag in (
            "-q", "--quiet", "--progress", "--no-progress", "--overlay", "--no-overlay",
            "--recurse-submodules", "--no-recurse-submodules", "--ignore-skip-worktree-bits",
        ):
            with self.subTest(flag=flag):
                self.assert_count(self.invoke(f"git checkout {flag} -- tracked.txt"), "discard", 1)
                self.assert_count(self.invoke(f"git checkout {flag} tracked.txt"), "discard", 1)
        separator = "-" * 2
        for flags in ("-f", "-qf", "-fq", "-f -q"):
            with self.subTest(flags=flags):
                forced_path = f"git checkout {flags} {separator} tracked.txt"
                self.assert_count(self.invoke(forced_path), "discard", 1)
                self.assert_allowed(self.invoke(forced_path + " # confirm-discard=1"))
        self.assert_allowed(self.invoke("git checkout -qf"))
        self.assert_count(self.invoke(f"git checkout {separator}force {separator} ."), "discard", 2)
        self.assert_count(self.invoke("git checkout ."), "discard", 2)
        self.assert_count(self.invoke("git checkout -q ."), "discard", 2)
        self.assert_count(self.invoke("git checkout tracked.txt other.txt"), "discard", 2)
        command = f'git -C "{self.base.as_posix()}" checkout -- tracked.txt'
        self.assert_count(self.invoke(command, cwd=self.home), "discard", 1)

    def test_git_checkout_tree_counts_staged_edits_and_branch_forms_pass(self):
        self.init_repo()
        self.commit("next")
        (self.base / "tracked.txt").write_text("staged\n", encoding="utf-8")
        self.git("add", "tracked.txt")
        self.assert_allowed(self.invoke("git checkout -- tracked.txt"))
        self.assert_allowed(self.invoke("git checkout -q -- tracked.txt"))
        self.assert_count(self.invoke("git checkout HEAD~1 -- tracked.txt"), "discard", 1)
        self.assert_count(self.invoke("git checkout -q HEAD~1 -- tracked.txt"), "discard", 1)
        self.git("branch", "feat/x")
        self.git("branch", "tracked.txt")
        (self.base / "tracked.txt").write_text("modified\n", encoding="utf-8")
        for command in (
            "git checkout main", "git checkout -q main", "git checkout feat/x", "git checkout tracked.txt",
            "git checkout -b feat/y", "git checkout -q -p -- tracked.txt",
            "git checkout -B feat/y", "git checkout --orphan feat/y", "git checkout --detach main",
            "git checkout -f", "git checkout -f main", "git checkout -p -- tracked.txt", "git checkout --patch -- tracked.txt",
        ):
            with self.subTest(command=command):
                self.assert_allowed(self.invoke(command))
        for flag in ("--ours", "--theirs", "--merge", "--conflict=diff3"):
            with self.subTest(flag=flag):
                self.assert_count(self.invoke(f"git checkout {flag} -- tracked.txt"), "discard", 1)

    def test_git_checkout_tree_without_separator_counts_path_discards(self):
        self.init_repo()
        other = self.base / "other.txt"
        other.write_text("initial\n", encoding="utf-8")
        self.git("add", "other.txt")
        self.git("commit", "-qm", "other file")
        self.git("branch", "feat/x")
        for path in (other, self.base / "tracked.txt"):
            path.write_text("modified\n", encoding="utf-8")
        self.assert_count(self.invoke("git checkout HEAD tracked.txt"), "discard", 1)
        self.git("add", "tracked.txt")
        self.assert_count(self.invoke("git checkout HEAD~1 ."), "discard", 2)
        self.assert_allowed(self.invoke("git checkout main"))
        self.assert_allowed(self.invoke("git checkout main feat/x"))

    def test_git_checkout_conflict_options_without_separator_count_discards(self):
        self.init_repo()
        (self.base / "tracked.txt").write_text("modified\n", encoding="utf-8")
        for flag in ("--ours", "--theirs", "--merge", "-m", "--conflict=diff3"):
            with self.subTest(flag=flag):
                self.assert_count(self.invoke(f"git checkout {flag} tracked.txt"), "discard", 1)
        self.assert_allowed(self.invoke("git checkout --merge main"))

    def test_git_checkout_merge_alias_counts_paths_and_allows_branch_switches(self):
        self.init_repo()
        (self.base / "tracked.txt").write_text("modified\n", encoding="utf-8")
        self.assert_count(self.invoke("git checkout -m -- tracked.txt"), "discard", 1)
        self.assert_allowed(self.invoke("git checkout -m main"))

    def test_git_checkout_pathspecs_without_separator_count_discards(self):
        self.init_repo()
        other = self.base / "other.txt"
        other.write_text("initial\n", encoding="utf-8")
        self.git("add", "other.txt")
        self.git("commit", "-qm", "other file")
        self.assert_allowed(self.invoke("git checkout '*.txt'"))
        for path in (other, self.base / "tracked.txt"):
            path.write_text("modified\n", encoding="utf-8")
        for command in (
            "git checkout '*.txt'", "git checkout HEAD '*.txt'", "git checkout '?????.txt' tracked.txt",
            "git checkout '[ot]*.txt'", "git checkout ':(glob)*.txt'", "git checkout :/",
        ):
            with self.subTest(command=command):
                self.assert_count(self.invoke(command), "discard", 2)
        self.assert_allowed(self.invoke("git checkout '*.py'"))
        self.assert_count(self.invoke("git checkout ':(invalid)*.txt'"), "discard", "unmeasured")

    def test_git_checkout_top_relative_pathspec_ignores_matching_commit_message(self):
        self.init_repo()
        self.commit("update tracked.txt")
        (self.base / "tracked.txt").write_text("modified\n", encoding="utf-8")
        with mock.patch("destructive_guard.resolves_to_commit") as resolve:
            code, stderr = self.in_process("git checkout ':/tracked.txt'")
        self.assertEqual(code, 2, stderr)
        self.assertIn("confirm-discard=1", stderr)
        resolve.assert_not_called()

    def test_git_checkout_many_plain_operands_require_unmeasured(self):
        from destructive_guard import git_run

        self.init_repo()
        self.files(count=13)
        paths = " ".join(f"build/file{index}.txt" for index in range(13))
        command = f"git checkout {paths}"
        self.assert_count(self.invoke(command), "discard", "unmeasured")
        with mock.patch("destructive_guard.git_run", wraps=git_run) as calls:
            self.assertEqual(self.in_process(command + " # confirm-discard=unmeasured"), (0, ""))
            self.assertLessEqual(calls.call_count, 1)

    def test_git_restore_counts_worktree_edits(self):
        self.init_repo()
        self.commit("next")
        self.assert_allowed(self.invoke("git restore tracked.txt"))
        (self.base / "tracked.txt").write_text("modified\n", encoding="utf-8")
        self.assert_count(self.invoke("git restore tracked.txt"), "discard", 1)
        self.assert_count(self.invoke("git restore -q tracked.txt"), "discard", 1)
        self.assert_count(self.invoke("git restore --staged --no-staged tracked.txt"), "discard", 1)
        self.assert_allowed(self.invoke("git restore tracked.txt # confirm-discard=1"))
        self.git("add", "tracked.txt")
        for command in ("git restore --staged tracked.txt", "git restore -S tracked.txt", "git restore tracked.txt"):
            self.assert_allowed(self.invoke(command))
        for command in (
            "git restore --staged --worktree tracked.txt", "git restore -SW tracked.txt",
            "git restore --source=HEAD~1 tracked.txt", "git restore --source HEAD~1 tracked.txt",
            "git restore -s HEAD~1 tracked.txt", "git restore -sHEAD~1 -- tracked.txt",
        ):
            with self.subTest(command=command):
                self.assert_count(self.invoke(command), "discard", 1)
        self.assert_allowed(self.invoke("git restore -p -SW tracked.txt"))

    def test_git_stash_drop_and_clear_require_entry_counts(self):
        self.init_repo()
        self.assert_allowed(self.invoke("git stash drop"))
        self.assert_allowed(self.invoke("git stash clear"))
        for index in range(2):
            (self.base / "tracked.txt").write_text(f"stash {index}\n", encoding="utf-8")
            self.git("stash", "push", "-q")
            self.assert_count(self.invoke("git stash drop"), "drop", 1)
        self.assert_count(self.invoke("git -P stash drop"), "drop", 1)
        self.assert_count(self.invoke("git stash drop 'stash@{1}'"), "drop", 1)
        self.assert_count(self.invoke("git stash clear"), "drop", 2)
        self.assert_allowed(self.invoke("git stash clear # confirm-drop=2"))
        for command in ("git stash", "git stash pop", "git stash list", "git stash apply", "git stash branch feat/x"):
            self.assert_allowed(self.invoke(command))

    def test_git_branch_force_counts_commits_left_behind(self):
        self.init_repo()
        self.git("checkout", "-qb", "feat/x")
        self.commit("one")
        self.commit("two")
        self.git("checkout", "-q", "main")
        for command in ("git branch -f feat/x main", "git branch --force feat/x main", "git branch -f feat/x"):
            result = self.invoke(command)
            self.assert_count(result, "drop", 2)
            self.assertIn("leaves behind 2 commits", result.stderr)
            self.assert_allowed(self.invoke(command + " # confirm-drop=2"))
        for flags in ("-fm", "-fM", "-fc", "-fC", "-f --list", "-fa", "-fr"):
            self.assert_allowed(self.invoke(f"git branch {flags} feat/x"))
        self.assert_allowed(self.invoke("git branch -f newname main"))
        self.git("branch", "retained", "feat/x")
        self.assert_allowed(self.invoke("git branch -f feat/x main"))

    def test_git_push_deletes_count_commits_found_nowhere_else(self):
        self.force_push_fixture()
        self.git("update-ref", "refs/remotes/origin/feat/x", "refs/remotes/origin/main")
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        commands = ("git push origin --delete feat/x", "git push -d origin refs/heads/feat/x",
                    "git push origin :feat/x", "git push origin +:feat/x")
        for command in commands:
            with self.subTest(command=command):
                result = self.invoke(command)
                self.assert_count(result, "drop", 1)
                self.assertNotIn("confirm-overwrite", result.stderr)
                self.assertIn("deletes origin/feat/x, dropping 1 commits found nowhere else", result.stderr)
                self.assert_allowed(self.invoke(command + " # confirm-drop=1"))
        self.git("branch", "retained", "refs/remotes/origin/feat/x")
        for command in commands:
            self.assert_allowed(self.invoke(command))

    def test_git_push_unknown_delete_prune_and_dry_run(self):
        self.init_repo()
        command = "git push origin :feat/x"
        result = self.invoke(command)
        self.assert_count(result, "drop", "new")
        self.assertIn("git fetch origin", result.stderr)
        self.assert_allowed(self.invoke(command + " # confirm-drop=new"))
        for args in ("--prune origin", "--prune --all origin"):
            result = self.invoke(f"git push {args}")
            self.assert_count(result, "drop", "unmeasured")
            self.assertIn("every branch on the remote without a local branch is deleted", result.stderr)
        for args in ("origin --delete feat/x", "origin :feat/x", "origin +:feat/x", "--prune origin",
                     "origin +main:main :feat/x"):
            for flag in ("-n", "--dry-run"):
                self.assert_allowed(self.invoke(f"git push {flag} {args}"))

    def test_git_push_counts_forced_updates_and_deletes_independently(self):
        self.force_push_fixture()
        initial = self.git("rev-parse", "HEAD")
        self.commit("deleted branch")
        self.git("update-ref", "refs/remotes/origin/feat/x", "HEAD")
        self.git("update-ref", "refs/heads/main", initial)
        command = "git push origin +main:main :feat/x"
        result = self.invoke(command)
        self.assert_count(result, "overwrite", 1)
        self.assert_count(result, "drop", 1)
        self.assert_allowed(self.invoke(command + " # confirm-overwrite=1 confirm-drop=1"))

    def test_git_push_counts_several_known_refs(self):
        self.init_repo()
        initial = self.git("rev-parse", "HEAD")
        for branch in ("one", "two", "three"):
            self.commit(branch)
            self.git("update-ref", f"refs/remotes/origin/{branch}", "HEAD")
        self.git("update-ref", "refs/heads/main", initial)
        result = self.invoke("git push origin +main:one :two :three")
        self.assert_count(result, "drop", 1)
        self.assert_count(result, "overwrite", 1)
        self.assert_count(self.invoke("git push origin :one :two :three"), "drop", 1)

    def test_git_push_many_refs_require_unmeasured_without_per_ref_calls(self):
        from destructive_guard import git_run

        self.init_repo()
        deletes = " ".join(f":feat/{index}" for index in range(12))
        for refs, kinds in ((deletes + " :feat/12", ("drop",)),
                            (deletes + " +main:main", ("drop", "overwrite"))):
            command = f"git push origin {refs}"
            with self.subTest(command=command), mock.patch("destructive_guard.git_run", wraps=git_run) as calls:
                code, stderr = self.in_process(command)
                self.assertEqual(code, 2, stderr)
                self.assertIn("# " + " ".join(f"confirm-{kind}=unmeasured" for kind in kinds), stderr)
                self.assertLessEqual(calls.call_count, 1)

    def test_git_push_branches_is_bulk_when_forced(self):
        self.init_repo()
        command = "git push --force origin --branches"
        result = self.invoke(command)
        self.assert_count(result, "overwrite", "unmeasured")
        self.assertIn("every branch or tag on the remote can be rewritten", result.stderr)
        self.assert_allowed(self.invoke(command + " # confirm-overwrite=unmeasured"))
        self.assert_allowed(self.invoke("git push origin --branches"))

    def test_git_force_push_accepts_remote_from_repo_option(self):
        remote = self.force_push_fixture()
        self.git("remote", "add", "elsewhere", str(remote))
        self.git("update-ref", "refs/remotes/elsewhere/main", "HEAD")
        self.git("branch", "--set-upstream-to", "elsewhere/main")
        for command in (
            "git push --repo=origin --force", "git push --repo origin -f",
            "git push --repo=elsewhere --force origin main",
        ):
            with self.subTest(command=command):
                result = self.invoke(command)
                self.assert_count(result, "overwrite", 1)
                self.assertIn("overwrites 1 commits on origin/main", result.stderr)
                self.assert_allowed(self.invoke(command + " # confirm-overwrite=1"))
        self.assert_allowed(self.invoke("git push --repo= --force"))
        result = self.invoke("git push --repo=origin --force main")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("confirm-overwrite=new", result.stderr)

    def test_git_new_discard_and_drop_forms_share_location_and_failure_rules(self):
        self.assert_allowed(self.invoke("ssh acme 'git checkout main'"))
        command = "ssh acme 'git checkout -- tracked.txt'"
        self.assert_count(self.invoke(command), "discard", "unmeasured")
        self.assert_allowed(self.invoke(command + " # confirm-discard=unmeasured"))
        self.assert_count(self.invoke("ssh acme 'git restore tracked.txt'"), "discard", "unmeasured")
        self.assert_allowed(self.invoke("git -C '$path' checkout -q main"))
        self.assert_count(self.invoke("git -C '$path' checkout -q -- tracked.txt"), "discard", "unmeasured")
        self.assert_count(self.invoke("git -C '$path' restore tracked.txt"), "discard", "unmeasured")
        commands = (
            ("git checkout -- tracked.txt", "discard"), ("git checkout HEAD -- tracked.txt", "discard"),
            ("git restore tracked.txt", "discard"), ("git restore tracked.txt other.txt", "discard"),
            ("git stash drop", "drop"), ("git stash clear", "drop"), ("git branch -f feat/x main", "drop"),
            ("git push origin :feat/x", "drop"), ("git push --prune origin", "drop"),
        )
        for command, kind in commands:
            with self.subTest(command=command):
                with mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(REPO)}):
                    self.assert_allowed(self.invoke(command))
                with mock.patch("subprocess.run", side_effect=OSError("unavailable")):
                    code, stderr = self.in_process(command)
                    self.assertEqual(code, 2, stderr)
                    self.assertIn(f"confirm-{kind}=unmeasured", stderr)

    def test_git_branch_unique_and_merged_commits(self):
        self.init_repo()
        self.git("checkout", "-qb", "feat/x")
        self.commit("one")
        self.commit("two")
        self.git("checkout", "-q", "main")
        for flags in ("-D", "-df", "--delete --force"):
            with self.subTest(flags=flags):
                self.assert_count(self.invoke(f"git branch {flags} feat/x"), "drop", 2)
        self.assert_allowed(self.invoke("git branch -D feat/x # confirm-drop=2"))
        self.assert_allowed(self.invoke("git branch -D missing"))
        self.git("merge", "-q", "--ff-only", "feat/x")
        self.assert_allowed(self.invoke("git branch -D feat/x"))
        self.assertIn("feat/x", self.git("branch", "--list"))

    def force_push_fixture(self):
        self.init_repo()
        remote = self.base / "remote.git"
        self.git("init", "-q", "-b", "main", "--bare", str(remote))
        self.git("remote", "add", "origin", str(remote))
        initial = self.git("rev-parse", "HEAD")
        self.commit("remote commit")
        self.git("push", "-qu", "origin", "main")
        self.git("update-ref", "refs/heads/main", initial)
        return remote

    def test_powershell_force_push_after_here_string_with_odd_quotes(self):
        self.force_push_fixture()
        command = "git commit -q -m @'\nit's a fix\n'@; git push --force origin main"
        result = self.invoke(command, "PowerShell")
        self.assert_count(result, "overwrite", 1)
        self.assertIn("overwrites 1 commits on origin/main", result.stderr)

    def test_powershell_force_push_after_or_around_block_comment(self):
        self.force_push_fixture()
        for command in ("<# it's #>\ngit push --force origin main", "git push <# note #> --force origin main"):
            with self.subTest(command=command):
                result = self.invoke(command, "PowerShell")
                self.assert_count(result, "overwrite", 1)
                self.assertIn("overwrites 1 commits on origin/main", result.stderr)

    def test_force_push_requires_overwrite_count(self):
        self.force_push_fixture()
        for command in (
            "git push --force origin main", "git push -f origin main",
            "git push --force-with-lease origin main", "git push --force-with-lease=main origin main",
            "git push origin +main:main", "git push --force origin HEAD", "git push --force",
        ):
            with self.subTest(command=command):
                result = self.invoke(command)
                self.assert_count(result, "overwrite", 1)
                self.assertIn("overwrites 1 commits on origin/main", result.stderr)
                self.assert_allowed(self.invoke(command + " # confirm-overwrite=1"))

    def test_amend_pushed_head_requires_overwrite_count(self):
        self.init_repo()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        repo = self.base.as_posix()
        amend = "git commit --amend --no-edit"
        detail = "amends a commit that is already on origin/main; a pushed commit gets a follow-up commit instead"
        commands = (
            (amend, "Bash", self.base, amend),
            ("git add notes.md && git commit -q --amend --no-edit", "Bash", self.base, "git commit -q --amend --no-edit"),
            (f'cd "{repo}" && git commit --amend -m x', "Bash", self.home, "git commit --amend -m x"),
            (f'pushd "{repo}" && {amend}', "Bash", self.home, amend),
            (f'git -C "{repo}" commit --amend -m x', "Bash", self.home, None),
            (f'git -c core.quotepath=false --git-dir="{repo}/.git" commit --amend', "Bash", self.home, None),
            ("git add notes.md; git commit -q --amend -m x", "PowerShell", self.base, "git commit -q --amend -m x"),
            ("git add notes.md; git commit -q --amend -F notes.md 2>&1 | Select-String x", "PowerShell", self.base,
             "git commit -q --amend -F notes.md 2>&1"),
            ('git commit -q --amend -m "$(git log -1 --format=%B | sed -n 1p)"', "Bash", self.base, None),
            ("git commit --amend -F - <<'EOF'\nx\nEOF", "Bash", self.base, "git commit --amend -F - <<'EOF'"),
            ("git commit --amend -F - <<'EOF'\n# confirm-overwrite=1\nEOF", "Bash", self.base,
             "git commit --amend -F - <<'EOF'"),
            *((f"git commit {option}", "Bash", self.base, None) for option in ("--am", "--ame", "--amen")),
        )
        for command, tool, cwd, invocation in commands:
            with self.subTest(command=command):
                result = self.invoke(command, tool, cwd)
                self.assert_count(result, "overwrite", 1)
                self.assertIn(f"- {invocation or command}: {detail}\n", result.stderr)
        self.assert_allowed(self.invoke(amend + " # confirm-overwrite=1"))
        result = self.invoke(amend + " # confirm-overwrite=2")
        self.assert_count(result, "overwrite", 1)
        self.assertIn(f"- {amend}: {detail}\n", result.stderr)
        self.assertIn("confirm-overwrite=2 does not match the measured 1\n", result.stderr)

    def test_amend_pushed_head_finds_containing_ref_and_prefers_upstream(self):
        self.init_repo()
        self.git("remote", "add", "origin", str(self.base / "remote.git"))
        self.git("update-ref", "refs/remotes/origin/zeta", "HEAD")
        self.commit("next")
        self.git("update-ref", "refs/remotes/origin/alpha", "HEAD")
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/alpha")
        self.git("reset", "-q", "--hard", "HEAD~1")
        self.git("branch", "--set-upstream-to", "origin/zeta")
        command = "git commit --amend --no-edit"
        for checkout, tracking in (
            (None, "origin/zeta"), (("--detach", "HEAD"), "origin/alpha"),
            (("--no-track", "-b", "fixture", "origin/zeta"), "origin/alpha"),
        ):
            with self.subTest(checkout=checkout):
                if checkout:
                    self.git("checkout", "-q", *checkout)
                result = self.invoke(command)
                self.assert_count(result, "overwrite", 1)
                self.assertIn(f"- {command}: amends a commit that is already on {tracking}; "
                              "a pushed commit gets a follow-up commit instead\n", result.stderr)

    def test_amend_unpushed_head_and_unborn_head_pass_silently(self):
        command = "git commit --amend --no-edit"
        with mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(REPO)}):
            self.assert_allowed(self.invoke(command))
        self.git("init", "-q", "-b", "main")
        self.assert_allowed(self.invoke(command))
        self.init_repo()
        self.assert_allowed(self.invoke(command))
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.commit("local")
        self.assert_allowed(self.invoke(command))
        self.assert_allowed(self.invoke("git add notes.md && " + command))

    def test_amend_text_in_commit_arguments_and_heredocs_is_not_an_option(self):
        self.init_repo()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        for command in (
            "git commit -m x", 'git commit -m "explain --amend"', 'git commit -m "git commit --amend"',
            'git commit -qm "--amend"', 'git commit -F "--amend"', 'git commit --mess "--amend"',
            "git commit --fixup=amend:HEAD", "git commit --fixup amend:HEAD", "git commit -- --amend",
            "git commit -F - <<'EOF'\nuse --amend only before a push\nEOF",
            "git commit -F - <<'EOF'\ngit commit --amend\nEOF",
        ):
            with self.subTest(command=command):
                self.assert_allowed(self.invoke(command))

    def test_amend_after_a_command_that_moves_head_is_unmeasured(self):
        self.init_repo()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        sha = self.git("rev-parse", "HEAD")
        amend = "git commit --amend --no-edit"
        reason = "amend unmeasured (an earlier command in the line changes HEAD or what is pushed)"
        for command in (
            f"git checkout -q {sha} && {amend}", f"git commit -m x && {amend}",
            f"bash -c 'git switch fixture' && {amend}", f"git merge fixture && bash -c '{amend}'",
            f"bash -c 'git cherry-pick {sha} && {amend}'", f'echo "$(git revert {sha})" && {amend}',
            f"git checkout -q {sha} && {amend} -F - <<'EOF'\nx\nEOF",
        ):
            with self.subTest(command=command):
                result = self.invoke(command)
                self.assert_count(result, "overwrite", "unmeasured")
                self.assertIn(f"{reason}\n", result.stderr)
        self.assert_allowed(self.invoke(f"git commit -m x && {amend} # confirm-overwrite=unmeasured"))

    def test_amend_after_push_or_ref_update_is_unmeasured(self):
        self.init_repo()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("branch", "alpha", "HEAD")
        self.commit("local")
        amend = "git commit --amend --no-edit"
        push = "git push origin HEAD:main"
        reason = "amend unmeasured (an earlier command in the line changes HEAD or what is pushed)"
        for earlier in (push, "git update-ref HEAD HEAD~1", "git symbolic-ref HEAD refs/heads/alpha"):
            with self.subTest(earlier=earlier):
                result = self.invoke(f"{earlier} && {amend}")
                self.assert_count(result, "overwrite", "unmeasured")
                self.assertIn(f"- {amend}: {reason}\n", result.stderr)
                self.assertIn("  # confirm-overwrite=unmeasured\n", result.stderr)
        self.assert_allowed(self.invoke(f"{amend} && {push}"))

    def test_amends_in_different_directories_track_head_movement_independently(self):
        for name in ("alpha", "beta"):
            repo = self.base / name
            repo.mkdir()
            self.init_repo(cwd=repo)
            self.git("update-ref", f"refs/remotes/origin/{name}", "HEAD", cwd=repo)
            self.commit("local", cwd=repo)

        amend = "git commit --amend --no-edit"
        via_cd = f"cd alpha && {amend}; cd ../beta && {amend}"
        self.assert_allowed(self.invoke(via_cd))
        self.assert_allowed(self.invoke("git -C alpha push origin HEAD:main; git -C beta commit --amend --no-edit"))

        self.git("update-ref", "refs/remotes/origin/beta", "HEAD", cwd=self.base / "beta")
        for command, invocation in (
            (via_cd, amend),
            ("git -C alpha commit -m x; git -C beta commit --amend --no-edit", "git -C beta commit --amend --no-edit"),
            (f"pushd alpha; git commit -m x; popd; cd beta && {amend}", amend),
            (f"bash -c 'cd alpha && git commit -m x'; cd beta && {amend}", amend),
            (f'echo "$(git -C alpha commit -m x)"; cd beta && {amend}', amend),
        ):
            with self.subTest(command=command):
                result = self.invoke(command)
                self.assert_count(result, "overwrite", 1)
                self.assertIn(f"- {invocation}: amends a commit that is already on origin/beta; "
                              "a pushed commit gets a follow-up commit instead\n", result.stderr)
                self.assertNotIn("unmeasured", result.stderr)

    def test_amend_after_head_movement_at_an_unknown_location_is_unmeasured(self):
        self.init_repo()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        amend = "git commit --amend --no-edit"
        for earlier in (
            'git -C "$W/alpha" checkout -q main', "ssh fixture 'git commit -m x'",
            "bash -c 'cd \"$W/alpha\" && git commit -m x'", 'echo "$(git -C $W/alpha commit -m x)"',
        ):
            with self.subTest(earlier=earlier):
                result = self.invoke(f"{earlier}; {amend}")
                self.assert_count(result, "overwrite", "unmeasured")
                self.assertIn(f"- {amend}: amend unmeasured (an earlier command in the line changes HEAD or what is pushed)\n",
                              result.stderr)

    def test_amend_after_checkout_in_subdirectory_is_unmeasured(self):
        self.init_repo()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.commit("local")
        (self.base / "sub").mkdir()
        amend = "git commit --amend --no-edit"
        for earlier in ("cd sub && git checkout -q origin/main; cd ..", "git -C sub checkout -q origin/main"):
            with self.subTest(earlier=earlier):
                result = self.invoke(f"{earlier} && {amend}")
                self.assert_count(result, "overwrite", "unmeasured")
                self.assertIn(f"- {amend}: amend unmeasured (an earlier command in the line changes HEAD or what is pushed)\n",
                              result.stderr)

    def test_amend_in_linked_worktree_tracks_its_own_head(self):
        self.init_repo()
        linked = self.base / "alpha"
        self.git("worktree", "add", "-qb", "alpha", str(linked))
        self.assert_allowed(self.invoke("git commit -m x; git -C alpha commit --amend --no-edit"))

        git_dir = Path(self.git("rev-parse", "--absolute-git-dir", cwd=linked)).as_posix()
        self.assert_allowed(self.invoke(f'git commit -m x; git --git-dir="{git_dir}" --work-tree="{linked.as_posix()}" '
                                        "commit --amend --no-edit"))

    def test_amend_after_shared_ref_change_in_linked_worktree_is_unmeasured(self):
        self.init_repo()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.commit("local")
        self.git("worktree", "add", "-qb", "alpha", str(self.base / "alpha"))
        amend = "git commit --amend --no-edit"
        for earlier in (
            "push origin HEAD:main", "update-ref refs/heads/alpha HEAD", "symbolic-ref refs/heads/alpha refs/heads/main",
        ):
            with self.subTest(earlier=earlier):
                result = self.invoke(f"git -C alpha {earlier}; {amend}")
                self.assert_count(result, "overwrite", "unmeasured")
                self.assertIn(f"- {amend}: amend unmeasured (an earlier command in the line changes HEAD or what is pushed)\n",
                              result.stderr)

    def test_amend_after_checkout_is_unmeasured_when_location_lookup_fails(self):
        from destructive_guard import GitFailure, git_run

        self.init_repo()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.commit("local")
        sub = self.base / "sub"
        sub.mkdir()
        amend = "git commit --amend --no-edit"
        command = f"cd sub && git checkout -q origin/main; cd .. && {amend}"
        for failed_dir in (sub, self.base):
            def fail_lookup(cwd, arguments, git_options=()):
                if Path(cwd) == failed_dir and arguments[:2] == ["rev-parse", "--show-toplevel"]:
                    if failed_dir == sub:
                        raise GitFailure()
                    return subprocess.CompletedProcess(arguments, 0, stdout="", stderr="")
                return git_run(cwd, arguments, git_options)

            with self.subTest(failed_dir=failed_dir), mock.patch("destructive_guard.git_run", side_effect=fail_lookup):
                code, stderr = self.in_process(command)
                self.assertEqual(code, 2, stderr)
                self.assertIn(f"- {amend}: amend unmeasured (an earlier command in the line changes HEAD or what is pushed)\n",
                              stderr)
                self.assertIn("  # confirm-overwrite=unmeasured\n", stderr)

    def test_amend_with_unknown_location_or_git_failure_is_unmeasured(self):
        amend = "git commit --amend"
        for command, reason in (
            (f"ssh fixture '{amend}'", "target is remote"), (f"cd '$path' && {amend}", "working directory is unmeasured"),
        ):
            with self.subTest(command=command):
                result = self.invoke(command)
                self.assert_count(result, "overwrite", "unmeasured")
                self.assertIn(f"{amend}: overwrite unmeasured ({reason})\n", result.stderr)
        with mock.patch("subprocess.run", side_effect=OSError("unavailable")):
            code, stderr = self.in_process(amend)
        self.assertEqual(code, 2, stderr)
        self.assertIn(f"- {amend}: overwrite unmeasured\n", stderr)
        self.assertIn("# confirm-overwrite=unmeasured\n", stderr)

    def test_amend_with_unreadable_head_is_unmeasured(self):
        self.init_repo()
        command = "git commit --amend"
        ref = self.base / ".git" / "refs" / "heads" / "main"
        for value in ("1" * len(self.git("rev-parse", "HEAD")), "invalid"):
            with self.subTest(value=value):
                ref.write_text(value + "\n", encoding="utf-8")
                result = self.invoke(command)
                self.assert_count(result, "overwrite", "unmeasured")
                self.assertIn(f"- {command}: overwrite unmeasured\n", result.stderr)

    def test_amend_and_force_push_sum_the_overwrite_count(self):
        self.force_push_fixture()
        amend = "git commit --amend"
        push = "git push --force origin main"
        header = f"{amend} -F - <<'EOF'"
        for command, invocation in ((f"{amend} && {push}", amend), (f"{header}\nit's ready\nEOF\n{push}", header)):
            with self.subTest(command=command):
                result = self.invoke(command)
                self.assert_count(result, "overwrite", 2)
                self.assertIn(f"- {invocation}: amends a commit that is already on origin/main; "
                              "a pushed commit gets a follow-up commit instead\n", result.stderr)
                self.assertIn(f"- {push}: overwrites 1 commits on origin/main\n", result.stderr)
                self.assert_allowed(self.invoke(command + " # confirm-overwrite=2"))

    def test_amend_measurement_resolves_worktree_once_and_ignores_non_movers(self):
        from destructive_guard import git_run

        self.init_repo()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        command = "git status; git diff; git log; git fetch; git stash; git commit --amend"
        with mock.patch("destructive_guard.git_run", wraps=git_run) as calls:
            code, stderr = self.in_process(command)
            self.assertEqual(code, 2, stderr)
            self.assertIn("- git commit --amend: amends a commit that is already on origin/main; "
                          "a pushed commit gets a follow-up commit instead\n", stderr)
            self.assertIn("# confirm-overwrite=1\n", stderr)
            self.assertEqual(calls.call_count, 3)
            self.assertEqual(calls.call_args_list[0].args[1], ["rev-parse", "--show-toplevel", "--git-common-dir"])
            calls.reset_mock()
            self.assertEqual(self.in_process('git commit -m "--amend"'), (0, ""))
            calls.assert_not_called()

    def test_amend_worktree_cache_is_shared_by_nested_commands(self):
        from destructive_guard import git_run

        self.init_repo()
        commit = "git commit -m x"
        amend = "git commit --amend"
        with mock.patch("destructive_guard.git_run", wraps=git_run) as calls:
            code, stderr = self.in_process(f"{commit} && bash -c 'git update-ref HEAD HEAD && {amend}' && {amend}")
            self.assertEqual(code, 2, stderr)
            self.assertIn("# confirm-overwrite=unmeasured\n", stderr)
            self.assertEqual(calls.call_count, 1)
            self.assertEqual(calls.call_args.args[1], ["rev-parse", "--show-toplevel", "--git-common-dir"])
            calls.reset_mock()
            for command in (f"{commit} && git push origin HEAD:main", f'{commit} && git commit -m "--amend"'):
                with self.subTest(command=command):
                    self.assertEqual(self.in_process(command), (0, ""))
            calls.assert_not_called()

    def test_plain_commit_is_not_an_amend_candidate(self):
        from destructive_guard import CANDIDATE

        for command in ("git commit -m x", "git commit -F notes.md", "git commit -F - <<'EOF'\nx\nEOF"):
            with self.subTest(command=command):
                self.assertIsNone(CANDIDATE.search(command))
                with mock.patch("destructive_guard.inspect_command", side_effect=AssertionError()):
                    self.assertEqual(self.in_process(command), (0, ""))

    def test_force_push_without_tracking_ref_requires_new(self):
        self.init_repo()
        self.git("branch", "feat/x")
        command = "git push --force origin feat/x"
        result = self.invoke(command)
        self.assert_count(result, "overwrite", "new")
        self.assertIn("git fetch origin", result.stderr)
        self.assert_allowed(self.invoke(command + " # confirm-overwrite=new"))
        self.assert_count(self.invoke("git push --force"), "overwrite", "new")
        self.assert_count(self.invoke("git push --force --delete origin feat/x"), "drop", "new")

    def test_git_redirections_are_not_operands(self):
        self.force_push_fixture()
        flag = "-" * 2
        force = f"git push {flag}force origin main"
        for suffix in ("", " 2>&1"):
            result = self.invoke(force + suffix)
            self.assert_count(result, "overwrite", 1)
            self.assertIn("overwrites 1 commits on origin/main", result.stderr)
            self.assertNotIn("origin/2>", result.stderr)

        self.git("update-ref", "refs/remotes/origin/feat/x", "refs/remotes/origin/main")
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        delete = f"git push origin {flag}delete feat/x"
        for tool, suffix in (("Bash", ""), ("Bash", " 2>&1 | tail -1"), ("PowerShell", " 2>$null")):
            with self.subTest(tool=tool, suffix=suffix):
                result = self.invoke(delete + suffix, tool)
                self.assert_count(result, "drop", 1)
                self.assertIn("deletes origin/feat/x, dropping 1 commits found nowhere else", result.stderr)
                self.assertNotIn("origin/2>", result.stderr)

        path = self.base / "file"
        path.write_text("staged\n", encoding="utf-8")
        self.git("add", "file")
        path.write_text("modified\n", encoding="utf-8")
        self.assert_count(self.invoke(f"git checkout {flag} file > out.txt"), "discard", 1)

    def test_multiple_kinds_require_independent_tokens(self):
        self.init_repo()
        self.files()
        (self.base / "tracked.txt").write_text("modified", encoding="utf-8")
        command = "rm -rf build; git reset --hard"
        result = self.invoke(command)
        self.assert_count(result, "delete", 3)
        self.assert_count(result, "discard", 1)
        self.assert_allowed(self.invoke(command + " # confirm-delete=3 confirm-discard=1"))

    def test_leading_words_and_executable_names(self):
        self.files()
        for prefix in (
            "sudo", "time", "env", "command", "nohup", "exec", "then", "do", "else", "elif",
            "{", "(", "!", "NAME=value", "sudo -n env NAME=value",
        ):
            with self.subTest(prefix=prefix):
                suffix = " }" if prefix == "{" else " )" if prefix == "(" else ""
                self.assert_count(self.invoke(f"{prefix} rm -rf build{suffix}"), "delete", 3)
        self.assert_count(self.invoke("/usr/bin/rm -rf build"), "delete", 3)
        self.init_repo()
        (self.base / "tracked.txt").write_text("modified", encoding="utf-8")
        for executable in ("/usr/bin/git", "git.exe", '"C:\\Program Files\\Git\\cmd\\git.exe"'):
            with self.subTest(executable=executable):
                self.assert_count(self.invoke(f"{executable} reset --hard"), "discard", 1)

    def test_local_nested_shells_and_remote_commands(self):
        self.files()
        for shell, flag, inner in (
            ("bash", "-c", "rm -rf build"), ("bash", "-lc", "rm -rf build"),
            ("sh", "-c", "rm -rf build"), ("zsh", "-c", "rm -rf build"),
            ("powershell", "-Command", "Remove-Item -Recurse build"),
            ("pwsh", "-c", "Remove-Item -Recurse build"), ("cmd", "/c", "rd /s /q build"),
        ):
            with self.subTest(shell=shell, flag=flag):
                command = f'{shell} {flag} "{inner}"'
                self.assert_count(self.invoke(command), "delete", 3)
                self.assert_allowed(self.invoke(command + " # confirm-delete=3"))
        self.assert_count(self.invoke("bash -c 'sh -c \"rm -rf build\"'"), "delete", 3)
        self.assert_count(self.invoke("cmd /c rd /s /q build"), "delete", 3)
        for command, kind in (
            ("ssh acme 'rm -rf build'", "delete"), ("ssh -p 22 acme rm -rf build", "delete"),
            ("wsl -e rm -rf build", "delete"), ("wsl -- rm -rf build", "delete"),
            ("wsl rm -rf build", "delete"), ("ssh acme 'git reset --hard'", "discard"),
            ('ssh acme bash -c "rm -rf build"', "delete"), ('wsl -e bash -c "rm -rf build"', "delete"),
            ("wsl -- git branch -D feat/x", "drop"), ("ssh acme 'git push --force origin main'", "overwrite"),
        ):
            with self.subTest(command=command):
                with mock.patch("destructive_guard.git_run", side_effect=AssertionError()):
                    with mock.patch("destructive_guard.measure_delete", side_effect=AssertionError()):
                        code, stderr = self.in_process(command)
                        self.assertEqual(code, 2, stderr)
                        self.assertIn(f"confirm-{kind}=unmeasured", stderr)
                        self.assertIn("target is remote", stderr)
                        self.assertEqual(self.in_process(command + f" # confirm-{kind}=unmeasured"), (0, ""))

    def test_git_global_options_are_measured_in_context(self):
        from destructive_guard import git_run

        self.init_repo()
        (self.base / "tracked.txt").write_text("modified", encoding="utf-8")
        command = f'git --no-pager -c core.quotepath=false -p --paginate --no-replace-objects --literal-pathspecs -C "{self.base.as_posix()}" reset --hard'
        self.assert_count(self.invoke(command, cwd=self.home), "discard", 1)
        git_dir = (self.base / ".git").as_posix()
        work_tree = self.base.as_posix()
        for options in (
            f'--git-dir="{git_dir}" --work-tree="{work_tree}" --namespace=',
            f'--git-dir "{git_dir}" --work-tree "{work_tree}" --namespace ""',
        ):
            with self.subTest(options=options):
                self.assert_count(self.invoke(f"git {options} reset --hard", cwd=self.home), "discard", 1)
        command = f'git --git-dir="{git_dir}" --work-tree="{work_tree}" reset --hard HEAD'
        with mock.patch("destructive_guard.git_run", wraps=git_run) as calls:
            code, stderr = self.in_process(command)
        self.assertEqual(code, 2, stderr)
        for call in calls.call_args_list:
            self.assertIn(f"--git-dir={git_dir}", call.args[2])
            self.assertIn(f"--work-tree={work_tree}", call.args[2])
        self.assert_count(self.invoke(f'git --bare --git-dir="{git_dir}" reset --hard'), "discard", "unmeasured")

    def test_git_global_options_before_restore(self):
        from destructive_guard import git_arguments

        self.init_repo()
        (self.base / "tracked.txt").write_text("modified", encoding="utf-8")
        flag = "-" * 2
        for option in ("no-optional-locks", "no-advice", "no-lazy-fetch", "fixture-flag", "exec-path",
                       "exec-path=/work/helpers", "html-path", "man-path", "info-path"):
            with self.subTest(option=option):
                self.assert_count(self.invoke(f"git {flag}{option} restore tracked.txt"), "discard", 1)
        for separate in (True, False):
            with self.subTest(separate=separate):
                context = []
                for option, value in (("config-env", "core.quotepath=FIXTURE_CONFIG"), ("attr-source", "HEAD")):
                    context.extend([flag + option, value] if separate else [f"{flag}{option}={value}"])
                context.extend(f"{flag}{option}" for option in ("glob-pathspecs", "noglob-pathspecs", "icase-pathspecs"))
                args = ["restore", "tracked.txt"]
                words = ["git", "-P", *context, f"{flag}super-prefix", "fixture/", *args]
                self.assertEqual(git_arguments(words, self.base), (args, self.base, context))

    def test_shell_specific_commas_and_brace_expansion(self):
        self.files("a", 1)
        self.files("b", 2)
        self.files("a,b", 4)
        self.files("preapost", 1)
        self.files("prebpost", 2)
        self.assert_count(self.invoke('Remove-Item -Recurse "a","b"', tool="PowerShell"), "delete", 3)
        self.assert_count(self.invoke('Remove-Item -Recurse "a,b"', tool="PowerShell"), "delete", 4)
        self.assert_count(self.invoke("rm -rf a,b"), "delete", 4)
        for target in ("{a,b}", "pre{a,b}post"):
            with self.subTest(target=target):
                self.assert_count(self.invoke(f"rm -rf {target}"), "delete", 3)
        for target in ("{a,{b,c}}", "{a,b", "a,b}"):
            with self.subTest(target=target):
                self.assert_count(self.invoke(f"rm -rf {target}"), "delete", "unmeasured")

    def test_directory_changes_update_measurement_cwd(self):
        self.files("one/build", 4)
        self.files("one/inner/build", 2)
        for command, tool, count in (
            ("cd one && rm -rf build", "Bash", 4), ("pushd one; rm -rf build", "Bash", 4),
            ("cd one; pushd inner; rm -rf build", "Bash", 2),
            ("Set-Location -Path one; Remove-Item -Recurse build", "PowerShell", 4),
            ("sl -LiteralPath one; Remove-Item -Recurse build", "PowerShell", 4),
            ("chdir one; rm -r build", "PowerShell", 4),
        ):
            with self.subTest(command=command):
                self.assert_count(self.invoke(command, tool=tool), "delete", count)
                self.assert_allowed(self.invoke(command + f" # confirm-delete={count}", tool=tool))
        self.assert_count(self.invoke("cd $VAR; rm -rf build"), "delete", "unmeasured")
        self.assert_count(self.invoke("cd $VAR; cd one; rm -rf build"), "delete", "unmeasured")
        self.assert_count(self.invoke("(cd one && rm -rf build); rm -rf build"), "delete", 4)
        self.assert_count(self.invoke("time (cd one && rm -rf build); rm -rf build"), "delete", 4)

    def test_pushed_directories_restore_the_previous_location(self):
        self.files("big", 3)
        self.files("small", 1)
        for tool, command, count in (
            ("Bash", "pushd big; ls; popd; rm -rf small", 1),
            ("Bash", "pushd -- big; popd --; rm -rf small", 1),
            ("Bash", "pushd big; pushd ../small; popd; rm -rf .", 3),
            ("Bash", "pushd big; (popd); rm -rf .", 3),
            ("PowerShell", "Push-Location big; Remove-Item -Recurse -Force .", 3),
            ("PowerShell", "Push-Location -LiteralPath big; Pop-Location; Remove-Item -Recurse -Force small", 1),
            ("Bash", "popd; rm -rf small", "unmeasured"),
            ("Bash", "pushd big; pushd $VAR; popd; rm -rf small", "unmeasured"),
            ("PowerShell", "Pop-Location; Remove-Item -Recurse -Force small", "unmeasured"),
            ("PowerShell", "Push-Location big; Pop-Location -StackName fixture; Remove-Item -Recurse small", "unmeasured"),
        ):
            with self.subTest(tool=tool, command=command):
                self.assert_count(self.invoke(command, tool=tool), "delete", count)
                self.assert_allowed(self.invoke(command + f" # confirm-delete={count}", tool=tool))

    def test_pushed_directories_ignore_redirection_arguments(self):
        self.files("big", 3)
        self.files("small", 1)
        for tool, command, count in (
            ("Bash", "pushd big > /dev/null; rm -rf .", 3),
            ("Bash", "pushd big >/dev/null 2>&1; rm -rf .", 3),
            ("Bash", "pushd big &>/dev/null; rm -rf .", 3),
            ("Bash", "pushd big >>/dev/null 2>/dev/null; rm -rf .", 3),
            ("Bash", "pushd big; popd > /dev/null; rm -rf small", 1),
            ("PowerShell", "Push-Location big > $null; Remove-Item -Recurse -Force .", 3),
            ("PowerShell", "Push-Location big *> $null; Remove-Item -Recurse -Force .", 3),
            ("PowerShell", "Push-Location big; Pop-Location 2> $null; Remove-Item -Recurse small", 1),
            ("Bash", 'pushd "" > /dev/null; rm -rf .', "unmeasured"),
            ("PowerShell", "Push-Location -LiteralPath '' > $null; Remove-Item -Recurse .", "unmeasured"),
        ):
            with self.subTest(tool=tool, command=command):
                self.assert_count(self.invoke(command, tool=tool), "delete", count)

    def test_background_ampersand_separates_bash_commands(self):
        from destructive_guard import segments

        self.files("one", 1)
        self.files("two", 2)
        command = "rm -rf one & rm -rf two"
        self.assert_count(self.invoke(command), "delete", 3)
        self.assert_allowed(self.invoke(command + " # confirm-delete=3"))
        self.assertEqual(list(segments(command, "PowerShell")), [command])
        for redirect in ("2>&1", ">&1", "&>output", "<&0"):
            with self.subTest(redirect=redirect):
                command = f"echo ready {redirect} rm -rf one"
                self.assertEqual(list(segments(command)), [command])
                self.assert_allowed(self.invoke(command))

    def test_powershell_switches_pipeline_and_dry_runs(self):
        self.files()
        for command in (
            "rm -Force build", "rm -rf build", "rd /s /q build",
            "Remove-Item -Recurse -WhatIf build", "Remove-Item -Recurse -wH build",
        ):
            with self.subTest(command=command):
                self.assert_allowed(self.invoke(command, tool="PowerShell"))
        command = "Get-ChildItem build | Remove-Item -Recurse"
        self.assert_count(self.invoke(command, tool="PowerShell"), "delete", "unmeasured")
        self.assert_allowed(self.invoke(command + " # confirm-delete=unmeasured", tool="PowerShell"))
        with mock.patch("destructive_guard.git_run", side_effect=AssertionError()):
            for command in (
                "git push --force -n origin main", "git push --force --dry-run origin main",
                "git clean -fd -n", "git clean -fd --dry-run",
            ):
                with self.subTest(command=command):
                    self.assertEqual(self.in_process(command), (0, ""))

    def test_comment_tokens_and_defensive_measurement_limits(self):
        self.files()
        for command in (
            "rm -rf build confirm-delete=3", 'rm -rf build "confirm-delete=3"',
            'echo "# confirm-delete=3"; rm -rf build',
        ):
            with self.subTest(command=command):
                self.assert_count(self.invoke(command), "delete", 3)
        self.assert_allowed(self.invoke("rm -rf build # confirm-delete=3"))
        for value in ("invalid", "0", "-1"):
            with self.subTest(cap=value), mock.patch.dict(os.environ, {"DESTRUCTIVE_GUARD_CAP": value}):
                self.assert_count(self.invoke("rm -rf build"), "delete", 3)
        with mock.patch("time.monotonic", side_effect=[0.0, 2.0]):
            code, stderr = self.in_process("rm -rf build")
        self.assertEqual(code, 2, stderr)
        self.assertIn("confirm-delete=unmeasured", stderr)
        self.assertNotIn("20000+", stderr)

    def test_branch_deletion_counts_selected_branches_together(self):
        self.init_repo()
        self.git("checkout", "-qb", "feat/a")
        self.commit("one")
        self.commit("two")
        self.git("branch", "feat/b")
        self.git("checkout", "-q", "main")
        command = "git branch -D feat/a feat/b missing"
        self.assert_count(self.invoke(command), "drop", 2)
        self.assert_allowed(self.invoke(command + " # confirm-drop=2"))
        self.assertIn("feat/a", self.git("branch", "--list"))
        self.assertIn("feat/b", self.git("branch", "--list"))

    def test_mixed_push_counts_keep_measured_commits(self):
        self.force_push_fixture()
        self.git("branch", "feat/x")
        self.git("branch", "feat/y")
        command = "git push --force origin main feat/x"
        self.assert_count(self.invoke(command), "overwrite", "1+new")
        self.assert_count(self.invoke(command + " # confirm-overwrite=new"), "overwrite", "1+new")
        self.assert_allowed(self.invoke(command + " # confirm-overwrite=1+new"))
        self.assert_count(self.invoke("git push --force origin feat/x feat/y"), "overwrite", "new")
        self.git("update-ref", "refs/remotes/origin/safe", "HEAD")
        self.assert_count(self.invoke("git push --force origin main:safe feat/x"), "overwrite", "0+new")

    def test_broad_force_pushes_and_option_values(self):
        self.force_push_fixture()
        for flag in ("--all", "--mirror", "--tags"):
            with self.subTest(flag=flag):
                command = f"git push --force {flag} origin"
                result = self.invoke(command)
                self.assert_count(result, "overwrite", "unmeasured")
                self.assertIn("every branch or tag on the remote can be rewritten", result.stderr)
                self.assert_allowed(self.invoke(command + " # confirm-overwrite=unmeasured"))
        self.assert_count(self.invoke("git push --mirror origin"), "overwrite", "unmeasured")
        for option in ("--repo", "--receive-pack", "--exec", "-o", "--push-option"):
            with self.subTest(option=option):
                command = f"git push --force {option} value origin main"
                self.assert_count(self.invoke(command), "overwrite", 1)
                self.assert_allowed(self.invoke(command + " # confirm-overwrite=1"))

    def test_indirect_deletes_require_unmeasured(self):
        for command, form in (
            ("find build -delete", "find -delete"),
            (r"find build -exec rm {} \;", "find -exec rm"),
            ("find build -execdir /bin/rm {} +", "find -execdir rm"),
            ("printf build | xargs -0 -n 1 rm -rf", "xargs recursive rm"),
            ("xargs --max-args 2 -- rm --recursive", "xargs recursive rm"),
            ('echo "$(rm -rf build)"', "$(...) substitution"),
            ("echo $(true; rm -rf build)", "$(...) substitution"),
            ("echo $(echo $(rm -rf build))", "$(...) substitution"),
            ('echo "`rm -rf build`"', "backtick substitution"),
        ):
            with self.subTest(command=command):
                result = self.invoke(command)
                self.assert_count(result, "delete", "unmeasured")
                self.assertIn(form, result.stderr)
                self.assert_allowed(self.invoke(command + " # confirm-delete=unmeasured"))
        self.assert_allowed(self.invoke("find build -print"))
        self.assert_allowed(self.invoke("xargs -n 1 rm"))
        self.assert_allowed(self.invoke("echo ready # $(rm -rf build)"))

    def test_whatif_false_still_requires_measurement(self):
        self.files()
        for switch in ("-WhatIf:$false", "-wH:false", "-WHATIF:FALSE"):
            with self.subTest(switch=switch):
                command = f"Remove-Item -Recurse {switch} build"
                self.assert_count(self.invoke(command, tool="PowerShell"), "delete", 3)
                self.assert_allowed(self.invoke(command + " # confirm-delete=3", tool="PowerShell"))
        for switch in ("-WhatIf", "-wh:$true", "-WHATIF:TRUE"):
            with self.subTest(switch=switch):
                self.assert_allowed(self.invoke(f"Remove-Item -Recurse {switch} build", tool="PowerShell"))

    def test_cmd_recursive_deletes_measure_directories_and_patterns(self):
        self.files("build", 2)
        self.files("build/nested", 1)
        (self.base / "build" / "keep.log").write_text("fixture", encoding="utf-8")
        for command in ("cmd /c del /s /q /f build", "cmd /c ERASE /S build", 'cmd /c "del /s build/*.txt"'):
            with self.subTest(command=command):
                count = 3 if "*.txt" in command else 4
                self.assert_count(self.invoke(command), "delete", count)
                self.assert_allowed(self.invoke(command + f" # confirm-delete={count}"))
        self.assert_count(self.invoke("cmd /c del /s *.txt"), "delete", 3)
        self.assert_count(self.invoke("cmd /c del /s build*/*.txt"), "delete", "unmeasured")
        self.assertEqual(len(list((self.base / "build").rglob("*.txt"))), 3)

    def test_temp_roots_and_scratchpad_parent_are_measured(self):
        from destructive_guard import is_temp

        root = self.files("temp", 1)
        self.files("temp/claude", 2)
        session = self.files("temp/claude/session", 1)
        other = self.files("temp/other", 1)
        local_root = self.files("local/Temp", 1)
        temp_roots = os.pathsep.join((str(root), str(local_root)))
        with mock.patch.dict(os.environ, {"DESTRUCTIVE_GUARD_TEMP_ROOTS": temp_roots}):
            for target in (root, root / "claude", local_root, local_root / "claude"):
                with self.subTest(target=target):
                    self.assertFalse(is_temp(str(target)))
            for target in (session, other, local_root / "other"):
                with self.subTest(target=target):
                    self.assertTrue(is_temp(str(target)))
            self.assertFalse(is_temp(str(self.base / "temp-other")))
            self.assertFalse(is_temp(str(Path(tempfile.gettempdir()) / "unlisted")))
        for target, count in ((root, 5), (root / "claude", 3)):
            with self.subTest(target=target):
                command = f'rm -rf "{target.as_posix()}"'
                self.assert_count(self.invoke(command, temp_roots=temp_roots), "delete", count)
        command = f'rm -rf "{session.as_posix()}"'
        self.assert_allowed(self.invoke(command, temp_roots=temp_roots))
        self.assertEqual(self.in_process(command, temp_roots=temp_roots), (0, ""))

    def test_every_count_pair_combines_without_exception(self):
        from destructive_guard import add_counts

        values = (0, 2, 20000, "3+", "new", "4+new", "5+,new", "unmeasured")
        for left in values:
            for right in values:
                with self.subTest(left=left, right=right):
                    self.assertEqual(add_counts(left, right), add_counts(right, left))
                    if "unmeasured" in (left, right):
                        self.assertEqual(add_counts(left, right), "unmeasured")
        for left, right, expected in (
            ("20000+", "new", "20000+,new"), ("20000+", "3+new", "20003+,new"),
            ("20000+,new", "4+", "20004+,new"), ("3+", 2, "5+"),
            ("new", "new", "new"), (0, "new", "0+new"), ("4+new", 2, "6+new"),
        ):
            with self.subTest(left=left, right=right):
                self.assertEqual(add_counts(left, right), expected)
        records = [("overwrite", "20000+", "capped"), ("overwrite", "new", "unknown")]
        with mock.patch("destructive_guard.measure_command", return_value=(records, [("overwrite", "20000+,new")])):
            self.assertEqual(self.in_process("git push --force"), (0, ""))
        with mock.patch("destructive_guard.measure_command", return_value=(records, [("overwrite", "20000++new")])):
            code, stderr = self.in_process("git push --force")
        self.assertEqual(code, 2, stderr)
        self.assertIn("confirm-overwrite=20000+,new", stderr)

    def test_empty_delete_targets_never_resolve_to_cwd(self):
        from destructive_guard import measure_delete

        self.files()
        for command in ("rm -rf ''", 'rm -rf ""', "rm -rf {,}"):
            with self.subTest(command=command):
                self.assert_allowed(self.invoke(command))
        for command in ("rm -rf '' build", "rm -rf {,build}"):
            with self.subTest(command=command):
                self.assert_count(self.invoke(command), "delete", 3)
        self.assert_allowed(self.invoke("Remove-Item -Recurse ''", tool="PowerShell"))
        with mock.patch("destructive_guard.resolve_target", side_effect=AssertionError()):
            self.assertEqual(measure_delete([""], str(self.base)), (0, ""))

    def test_git_outside_repository_passes(self):
        from destructive_guard import NotRepository, git_run

        with mock.patch("destructive_guard.git_run", side_effect=NotRepository()):
            self.assertEqual(self.in_process("git reset --hard"), (0, ""))
        result = subprocess.CompletedProcess([], 128, "", "fatal: not a git repository")
        with mock.patch("subprocess.run", return_value=result), self.assertRaises(NotRepository):
            git_run(self.base, ["diff", "--name-only", "HEAD"])

    def in_process(self, command, temp_roots=""):
        from destructive_guard import main

        stderr = io.StringIO()
        with mock.patch("destructive_guard.read_payload", return_value=self.payload(command)):
            with mock.patch.dict(os.environ, {"DESTRUCTIVE_GUARD_TEMP_ROOTS": temp_roots}), contextlib.redirect_stderr(stderr):
                code = main()
        return code, stderr.getvalue()

    def test_git_timeout_and_other_failures_are_unmeasured(self):
        for failure in (subprocess.TimeoutExpired("git", 1.5), OSError("unavailable")):
            with self.subTest(failure=type(failure).__name__):
                with mock.patch("subprocess.run", side_effect=failure):
                    code, stderr = self.in_process("git reset --hard HEAD~1")
                    self.assertEqual(code, 2)
                    self.assertIn("confirm-discard=unmeasured", stderr)
                    self.assertIn("confirm-drop=unmeasured", stderr)
                    self.assertEqual(self.in_process(
                        "git reset --hard HEAD~1 # confirm-discard=unmeasured confirm-drop=unmeasured"
                    ), (0, ""))
                    self.assertEqual(self.in_process(
                        "git reset --hard # confirm-discard=unmeasured"
                    ), (0, ""))
        result = subprocess.CompletedProcess([], 128, "", "fatal: invalid reference")
        with mock.patch("subprocess.run", return_value=result):
            code, stderr = self.in_process("git reset --hard missing")
            self.assertEqual(code, 2)
            self.assertIn("confirm-discard=unmeasured", stderr)

    def test_fast_path_does_not_inspect_or_spawn(self):
        with mock.patch("destructive_guard.inspect_command", side_effect=AssertionError()):
            with mock.patch("subprocess.run", side_effect=AssertionError()):
                with mock.patch("os.walk", side_effect=AssertionError()), mock.patch("os.path.realpath", side_effect=AssertionError()):
                    self.assertEqual(self.in_process("echo ready"), (0, ""))

    def test_exception_fails_open(self):
        with mock.patch("destructive_guard.inspect_command", side_effect=RuntimeError("fixture")):
            self.assertEqual(self.in_process("rm -rf build"), (0, "destructive_guard: internal error RuntimeError\n"))


class ShellReadTests(unittest.TestCase):
    def test_powershell_word_split_keeps_quoted_script_before_here_string(self):
        from shell_read import command_words

        text = "pwsh -Command 'Write-Output 1' @'\nit's\n'@"
        self.assertEqual(
            command_words(text, posix=False, keep_quotes=True),
            ["pwsh", "-Command", "'Write-Output 1'", "@", "it", "s", "@"],
        )

    def test_powershell_segments_after_here_string_with_odd_quotes(self):
        from shell_read import segments

        suffix = "Remove-Item -Recurse -Force alpha"
        for text in ("$m = @'\nit's fine\n'@", '$m = @"\nsay "hi\n"@'):
            for newline in ("\n", "\r\n"):
                with self.subTest(text=text, newline=newline):
                    here_string = text.replace("\n", newline)
                    self.assertEqual(list(segments(f"{here_string}; {suffix}", "PowerShell")), [here_string, suffix])

    def test_bash_here_string_like_text(self):
        from shell_read import segments

        text = "$m = @'\nit's fine\n'@; Remove-Item -Recurse -Force alpha"
        self.assertEqual(list(segments(text, "Bash")), ["$m = @'\nit's fine", "'@; Remove-Item -Recurse -Force alpha"])

    def test_powershell_segments_replace_block_comment_with_spaces(self):
        from shell_read import segments

        comment = "<# it's\nx #>"
        text = f"Write-Output a {comment} b; Write-Output c"
        first = f"Write-Output a {' ' * len(comment)} b"
        second = "Write-Output c"
        comments = []
        self.assertEqual(list(segments(text, "PowerShell", comments)), [first, second])
        self.assertEqual(comments, [])
        self.assertEqual(list(segments(text, "PowerShell", with_offsets=True)), [(0, first), (text.index(second), second)])

    def test_bash_block_comment_like_text(self):
        from shell_read import segments

        text = "echo hi <# it's #>; rm -rf alpha"
        self.assertEqual(list(segments(text, "Bash")), [text])

    def test_unquoted_occurrences(self):
        from shell_read import command_occurrences, without_heredocs

        text = "echo 'rm -rf quoted' \"gh pr list\" # rm -rf comment\n(cat <<'EOF'\nrm -rf body\nEOF\n{gh pr list})"
        def commands(source):
            return [(hit.name, hit.line) for hit in command_occurrences(source, "Bash", {"rm", "gh"})]

        self.assertEqual(commands(text), [("rm", "rm -rf body"), ("gh", "{gh pr list})")])
        self.assertEqual(commands(without_heredocs(text)), [("gh", "{gh pr list})")])
        self.assertEqual(commands(r'echo \" \rm -rf build'), [("rm", r'echo \" \rm -rf build')])

    def test_arithmetic_shifts_are_not_heredoc_openers(self):
        from shell_read import without_heredocs

        arithmetic = "x=$((1 << (2)))\n((y = ((1 + 1)) << 3))\n"
        document = "cat > note.md <<'DONE'\n"
        unfinished = "cat > other.md <<'EOF'\ngh pr list"
        text = arithmetic + document + "fixture\nDONE\n" + unfinished
        self.assertEqual(without_heredocs(text), arithmetic + document + unfinished)

    def test_invocations_filters_and_unwraps_xargs(self):
        from shell_read import invocations

        result = invocations('echo 3 | xargs -n 1 gh search issues "fixture title" | tail', "Bash", names={"gh"})
        call, = result.calls
        self.assertEqual(call.words, ["gh", "search", "issues", "fixture title"])
        self.assertEqual(call.arguments, 'search issues "fixture title"')
        self.assertEqual(result.unread, [])

    def test_redirections_are_removed_from_words_only(self):
        from shell_read import invocations

        for tool, redirects in (
            ("Bash", '2>err 3>>log 4>&2 &>both >out <input 5> "two words" >"file name"'),
            ("PowerShell", '2>$null *>out 3>&1 4> "two words" 5>"file name"'),
        ):
            with self.subTest(tool=tool):
                args = f'pr {redirects} list ">literal"'
                call, = invocations(f"gh {args}", tool, names={"gh"}).calls
                self.assertEqual(call.words, ["gh", "pr", "list", ">literal"])
                self.assertEqual(call.arguments, args)
        call, = invocations("xargs >out gh pr list", "Bash", names={"gh"}).calls
        self.assertEqual(call.words, ["gh", "pr", "list"])
        call, = invocations("(gh pr list>out)", "Bash", names={"gh"}).calls
        self.assertEqual(call.arguments, "pr list>out")

    def test_invocations(self):
        from shell_read import invocations

        for tool, command, expected in (
            ("Bash", 'echo "fixture text" | cat', [("echo", '"fixture text"', False), ("cat", "", False)]),
            ("Bash", "for x in a b; do echo $x; done", [("echo", "$x", False)]),
            ("Bash", """bash -c 'echo "fixture text"'""",
             [("bash", """-c 'echo "fixture text"'""", False), ("echo", '"fixture text"', False)]),
            ("Bash", "X=$(echo fixture)", [("echo", "fixture", False)]),
            ("Bash", "echo \x000\x00 $(printf fixture)",
             [("echo", "\x000\x00 $(printf fixture)", False), ("printf", "fixture", False)]),
            ("Bash", "echo `printf fixture`", [("echo", "`printf fixture`", False), ("printf", "fixture", False)]),
            ("Bash", "ssh host 'echo fixture'", [("ssh", "host 'echo fixture'", False), ("echo", "fixture", True)]),
            ("Bash", "cat <<EOF\necho fixture\nEOF\nprintf done", [("cat", "<<EOF", False), ("printf", "done", False)]),
            ("Bash", 'timeout 30 echo "$(printf fixture)"',
             [("echo", '"$(printf fixture)"', False), ("printf", "fixture", False)]),
            ("PowerShell", '$x = Write-Output "fixture text"', [("write-output", '"fixture text"', False)]),
        ):
            with self.subTest(tool=tool, command=command):
                calls = invocations(command, tool).calls
                self.assertEqual([(call.words[0], call.arguments, call.remote) for call in calls], expected)
        result = invocations('X=fixture timeout 30 echo ok # fixture comment', "Bash")
        call, = result.calls
        self.assertEqual(call.prefix_assignments, ["X=fixture"])
        self.assertEqual(result.comments, [" fixture comment"])

    def test_comment_override(self):
        from _common import comment_override

        comments = ["other: fixture", "  fixture-ok:   ", "\tfixture-ok: first  ", "fixture-ok: second"]
        self.assertEqual(comment_override(comments, "fixture-ok"), "first")
        self.assertIsNone(comment_override(comments[:2], "fixture-ok"))

    def test_installed_tool(self):
        from _common import installed_tool

        with tempfile.TemporaryDirectory(dir=REPO) as directory:
            home = Path(directory).resolve()
            local = home / ".claude" / "local"
            local.mkdir(parents=True)
            record = local / "installed.json"
            folder = home / "fixture install"
            relative = "tools/fixture.py"
            target = folder / relative
            self.assertIsNone(installed_tool(home, relative))
            record.write_text(json.dumps({"folder": "fixture install"}), encoding="utf-8")
            self.assertIsNone(installed_tool(home, relative))
            record.write_text(json.dumps({"folder": str(folder)}), encoding="utf-8")
            self.assertIsNone(installed_tool(home, relative))
            target.parent.mkdir(parents=True)
            target.touch()
            self.assertEqual(installed_tool(home, relative), target.as_posix())


class GhAccountGuardTests(HookCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.home))).resolve()
        local = self.home / ".claude" / "local"
        local.mkdir(parents=True)
        self.machine = local / "machine.json"
        self.machine.write_text(json.dumps({"gh_accounts": {"default": "fixture-login"}}), encoding="utf-8")
        self.folder = self.home / "fixture install"
        self.record = local / "installed.json"
        self.record.write_text(json.dumps({"folder": str(self.folder)}), encoding="utf-8")
        self.ghx = self.folder / "tools" / "ghx.py"
        self.ghx.parent.mkdir(parents=True)
        self.ghx.touch()
        self.log = self.home / ".claude" / "plain-gh-log.jsonl"

    def invoke(self, command=None, tool="Bash", raw=None):
        return self.run_hook("command_guard.py", {
            "tool_name": tool, "tool_input": {"command": command}, "cwd": "/work/alpha",
        }, raw=raw)

    def assert_silent(self, result):
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def assert_refused(self, result, *arguments, auth_switch=False):
        self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
        self.assertTrue(result.stderr.startswith("gh-account-guard: blocked a plain gh call."))
        self.assertEqual(result.stderr.count("Run instead:\n"), int(bool(arguments)))
        self.assertEqual(
            [line for line in result.stderr.splitlines() if line.startswith("  python ")],
            [f'  python "{self.ghx.as_posix()}" {argument}' for argument in arguments],
        )
        if auth_switch:
            flag = "-" * 2
            message = (
                "gh auth switch changes the active account for every session on this machine. Do not switch; "
                f'run the gh command you need as python "{self.ghx.as_posix()}" {flag}user <login> <gh arguments>.'
            )
            self.assertEqual(result.stderr.count(message), 1)
            self.assertEqual(result.stderr.splitlines()[-2], message)

    def test_powershell_gh_after_here_string_with_odd_quotes(self):
        command = "$m = @'\nit's fine\n'@; gh pr list"
        self.assert_refused(self.invoke(command, "PowerShell"), "pr list")

    def test_powershell_nested_gh_in_here_string_with_odd_quotes(self):
        command = 'pwsh -Command @"\nsay "hi\ngh pr list\n"@'
        self.assert_refused(self.invoke(command, "PowerShell"), "pr list @")

    def test_powershell_remote_gh_in_here_string_with_odd_quotes(self):
        command = "ssh fixture pwsh -c @'\nit's\ngh pr list\n'@"
        self.assert_silent(self.invoke(command, "PowerShell"))

    def test_powershell_here_string_body_verdicts(self):
        self.assert_refused(self.invoke('$m = @"\n$(gh pr list)\n"@', "PowerShell"), "pr list")
        self.assert_refused(self.invoke("pwsh -Command @'\ngh pr list\n'@", "PowerShell"), "pr list @")

    def test_powershell_gh_after_block_comment(self):
        self.assert_refused(self.invoke("<# it's #>\ngh pr list", "PowerShell"), "pr list")

    def test_powershell_gh_text_in_block_comment(self):
        self.assert_silent(self.invoke("<# gh pr list #>\nWrite-Output ok", "PowerShell"))

    def test_refused_calls(self):
        flag = "-" * 2
        for command, arguments in (
            (f"gh pr create {flag}fill", f"pr create {flag}fill"),
            ("gh.exe api repos/x/y", "api repos/x/y"),
            ("cd /work/alpha && gh pr view 3 | tail -1", "pr view 3"),
            (f"X=$(gh pr view 3 {flag}json state)", f"pr view 3 {flag}json state"),
            ("echo `gh pr view 3`", "pr view 3"),
            ("if gh pr checks 3; then echo ok; fi", "pr checks 3"),
            ("while gh pr checks 3; do echo ok; done", "pr checks 3"),
            ("until gh pr checks 3; do echo ok; done", "pr checks 3"),
            ("for n in 3 4; do gh pr merge $n; done", "pr merge $n"),
            ("timeout 30 gh pr checks 3", "pr checks 3"),
            ("timeout -k 5 30 gh pr checks 3", "pr checks 3"),
            (
                f"timeout -s TERM {flag}kill-after=5 {flag}signal=TERM {flag}foreground "
                f"{flag}preserve-status -v 30 gh pr checks 3",
                "pr checks 3",
            ),
            ('bash -c "gh pr list"', "pr list"),
            ("echo 3 | xargs gh pr view", "pr view"),
            ('echo 3 | xargs gh search issues "fixture title"', 'search issues "fixture title"'),
            (f'gh  pr create {flag}title "fixture title"', f'pr create {flag}title "fixture title"'),
            ('echo "<<TOKEN"\ngh pr list', "pr list"),
            ("cat <<EOF\ngh pr create\nEOF\ngh pr list", "pr list"),
            ("RESULT=$(echo fixture) gh pr list", "pr list"),
        ):
            with self.subTest(command=command):
                self.assert_refused(self.invoke(command), arguments)

    def test_auth_switch_is_refused(self):
        flag = "-" * 2
        switch = f"gh auth switch {flag}user fixture-login"
        create = f"pr create {flag}fill"
        for command, arguments in (
            ("gh auth switch", ()),
            (switch, ()),
            (f"{switch}; gh {create}", (create,)),
            (f"{switch}; gh {create}; gh auth switch", (create,)),
        ):
            with self.subTest(command=command):
                self.assert_refused(self.invoke(command), *arguments, auth_switch=True)

    def test_powershell_assignments(self):
        arguments = f"pr view 3 {'-' * 2}json state"
        for assignment in ("$s = ", "$s=", "$script:s = ", "$env:RESULT= "):
            with self.subTest(assignment=assignment):
                result = self.invoke(f"{assignment}gh {arguments} | ConvertFrom-Json", "PowerShell")
                self.assert_refused(result, arguments)
        self.assert_silent(self.invoke("$s = Get-Date", "PowerShell"))
        self.assert_refused(self.invoke('$env:GH_TOKEN = "abc"; gh api user', "PowerShell"), "api user")

    def test_literal_substitution_marker_is_ordinary_text(self):
        for command in ("gh pr list; echo \x000\x00", "gh pr list; echo \x000\x00 $(echo fixture)"):
            with self.subTest(command=command):
                result = self.invoke(command)
                self.assert_refused(result, "pr list")
                self.assertNotIn("internal error", result.stderr)

    def test_bash_case_arms(self):
        self.assert_refused(self.invoke("case $x in a) gh pr list ;; esac"), "pr list")
        self.assert_silent(self.invoke("case $x in a) echo ok ;; esac"))

    def test_powershell_conditional(self):
        self.assert_refused(self.invoke("if (Test-Path build) { gh pr list }", "PowerShell"), "pr list")
        self.assert_silent(self.invoke("if (Test-Path build) { Get-ChildItem build }", "PowerShell"))

    def test_wrapper_commands_and_unread_occurrences(self):
        for tool, command in (
            ("Bash", "(cd /work/alpha && gh pr list)"),
            ("Bash", "time (gh pr list)"),
            ("Bash", "f() { gh pr list; }; f"),
            ("PowerShell", "if ($x) { echo a } else { gh pr list }"),
            ("Bash", "coproc gh pr list"),
            ("Bash", "docker run gh pr list"),
            ("Bash", "xargs echo gh pr list"),
        ):
            with self.subTest(tool=tool, command=command):
                self.assert_refused(self.invoke(command, tool), "pr list")
        for command in (
            "echo gh pr list", "grep gh notes.txt", "which gh", "cat gh.txt", "ls (gh.txt)",
            "coproc gh auth status", "coproc gh help", "coproc GH_TOKEN=fixture gh pr list",
            "GH_TOKEN=fixture coproc gh pr list", "ssh host gh pr list",
        ):
            with self.subTest(command=command):
                self.assert_silent(self.invoke(command))
        self.assert_refused(
            self.invoke("xargs -P $(gh issue list) echo gh pr list; gh run list"),
            "issue list", "pr list", "run list",
        )

    def test_unread_gh_distinguishes_commands_from_operands(self):
        flag = "-" * 2
        for tool, command in (
            ("Bash", "brew install gh jq"),
            ("Bash", "apt install gh jq"),
            ("Bash", "git -C /src/gh status"),
            ("Bash", "ls tools/gh -la"),
            ("Bash", "which gh"),
            ("Bash", f"python /work/fixture/tools/ghx.py pr list -R owner/gh {flag}json number"),
            ("Bash", f"python tools/ghx.py pr list -R gh {flag}json number"),
            ("PowerShell", "scoop install gh git"),
            ("PowerShell", "winget install gh git"),
        ):
            with self.subTest(tool=tool, command=command):
                self.assert_silent(self.invoke(command, tool))
        for command, replacement in (
            ("gh pr list", "pr list"),
            (r"find . -name x -exec gh pr view {} \;", r"pr view {} \;"),
            (r"find . -name x -execdir ./tools/gh pr view {} \;", r"pr view {} \;"),
            ("echo 1 | xargs gh pr view", "pr view"),
            ("sudo gh pr list", "pr list"),
            ("fixture-wrapper gh pr list", "pr list"),
            ("fixture-wrapper -v gh pr list", "pr list"),
        ):
            with self.subTest(command=command):
                self.assert_refused(self.invoke(command), replacement)

    def test_gh_calls_after_arithmetic_or_unterminated_heredoc(self):
        for command, arguments in (
            ("x=$((1 << 2))\ngh pr list", "pr list"),
            ("(( y = 1 << 3 ))\ngh pr merge 5", "pr merge 5"),
            ("cat > note.md <<'EOF'\ngh pr list", "pr list"),
        ):
            with self.subTest(command=command):
                self.assert_refused(self.invoke(command), arguments)
        self.assert_silent(self.invoke("cat <<'EOF'\nrun gh pr list later\nEOF"))

    def test_multiple_calls_in_order(self):
        self.assert_refused(self.invoke("gh pr list; gh run list", "PowerShell"), "pr list", "run list")
        self.assert_refused(self.invoke("gh pr list 2>&1"), "pr list 2>&1")
        self.assert_refused(
            self.invoke('echo "$(echo $(gh pr view 3); gh issue list)" && gh run list'),
            "pr view 3", "issue list", "run list",
        )
        self.assert_refused(
            self.invoke('bash -c "$(gh issue list); gh pr view $(echo 3)"'),
            "issue list", "pr view $(echo 3)",
        )
        self.assert_refused(self.invoke("RESULT=$(gh issue list) gh pr list"), "issue list", "pr list")
        self.assert_refused(self.invoke('$env:GH_TOKEN = "fixture"; gh pr list', "PowerShell"), "pr list")
        arguments = [f"pr view {number}" for number in range(25)]
        self.assert_refused(self.invoke("; ".join(f"gh {argument}" for argument in arguments)), *arguments)

    def test_allowed_calls(self):
        flag = "-" * 2
        for command in (
            "python tools/ghx.py pr create", "gh", "gh auth", "gh auth status",
            f"gh auth token {flag}user fixture-login", "gh auth login", "gh auth logout",
            "gh auth refresh", "gh auth setup-git", f"gh auth switch {flag}help",
            f"gh {flag}version", f"gh pr create {flag}help", "timeout 30 git status",
            'echo "gh pr create"', 'grep "gh pr" notes.txt', 'git commit -m "use gh pr view"',
            "echo '$(gh pr create)'", "cat <<EOF\ngh pr create\nEOF",
            "cat <<-'EOF'\n\tgh pr create\n\tEOF", "ssh host 'gh pr list'", "wsl -e gh pr list",
            "GH_TOKEN=abc gh api user", "OTHER=fixture GITHUB_TOKEN=abc gh api user",  # gitleaks:allow
            "GH_ENTERPRISE_TOKEN=abc gh api user", "GITHUB_ENTERPRISE_TOKEN=abc gh api user",
            "echo fixture", "# $(gh pr create)",
        ):
            with self.subTest(command=command):
                self.assert_silent(self.invoke(command))

    def test_ignored_payloads(self):
        self.assert_silent(self.invoke("gh pr create", "Write"))
        for raw in ("", "{}", "[]", "not json", '{"tool_name": "Bash", "tool_input": {"command": 3}}'):
            with self.subTest(raw=raw):
                self.assert_silent(self.invoke(raw=raw))

    def test_override_logs_one_row(self):
        flag = "-" * 2
        switch = f"auth switch {flag}user fixture-login"
        create = f'pr create {flag}title "fixture title"'
        cases = (
            ("gh pr list # plain-gh-ok: fixture", ["pr list"], "fixture"),
            ("gh pr list #plain-gh-ok: fixture", ["pr list"], "fixture"),
            (f"gh {switch} # plain-gh-ok: clone before the repo exists", [switch], "clone before the repo exists"),
            (f"gh {switch}; gh {create} # plain-gh-ok: fixture", [switch, create], "fixture"),
        )
        for count, (command, calls, reason) in enumerate(cases, 1):
            with self.subTest(command=command):
                self.assert_silent(self.invoke(command))
                lines = self.log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(lines), count)
                row = json.loads(lines[-1])
                self.assertEqual(set(row), {"timestamp", "cwd", "reason", "calls"})
                self.assertEqual(row["cwd"], "/work/alpha")
                self.assertEqual(row["reason"], reason)
                self.assertEqual(row["calls"], calls)
                self.assertTrue(row["timestamp"])

    def test_override_log_omits_other_statements(self):
        command = "export FIXTURE_VALUE=abc; gh pr list # plain-gh-ok: fixture"
        self.assert_silent(self.invoke(command))
        log = self.log.read_text(encoding="utf-8")
        self.assertEqual(json.loads(log)["calls"], ["pr list"])
        self.assertNotIn("FIXTURE_VALUE", log)

    def test_override_without_refusal_is_not_logged(self):
        command = "echo done # plain-gh-ok: reason"
        self.assert_silent(self.invoke(command))
        self.assertFalse(self.log.exists())

    def test_empty_or_quoted_override_is_refused(self):
        self.assert_refused(self.invoke("gh pr list # plain-gh-ok:   "), "pr list")
        self.assert_refused(self.invoke('gh pr list; echo "# plain-gh-ok: fixture"'), "pr list")
        self.assert_refused(self.invoke("gh pr create # never write plain-gh-ok: unless needed"), "pr create")
        self.assertFalse(self.log.exists())

    def test_log_write_failure_still_allows(self):
        self.log.mkdir()
        self.assert_silent(self.invoke("gh pr list # plain-gh-ok: fixture"))

    def test_no_account_routing(self):
        for machine in ({}, {"gh_accounts": {}}, {"gh_accounts": ["fixture-login"]}):
            with self.subTest(machine=machine):
                self.machine.write_text(json.dumps(machine), encoding="utf-8")
                self.assert_silent(self.invoke("gh pr list"))

    def test_no_installed_wrapper(self):
        self.record.unlink()
        self.assert_silent(self.invoke("gh pr list"))
        for record in ("not json", "[]", '{"folder": "relative"}', json.dumps({"folder": str(self.home)})):
            with self.subTest(record=record):
                self.record.write_text(record, encoding="utf-8")
                self.assert_silent(self.invoke("gh pr list"))


class InstalledCommandGuardCase(HookCase):
    tools = ()

    def setUp(self):
        self.configure(self.tools)

    def configure(self, tools):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.home))).resolve()
        local = self.home / ".claude" / "local"
        local.mkdir(parents=True)
        self.folder = self.home / "fixture install"
        (self.folder / "tools").mkdir(parents=True)
        (local / "installed.json").write_text(json.dumps({"folder": str(self.folder)}), encoding="utf-8")
        for name in tools:
            (self.folder / "tools" / name).touch()

    def invoke(self, command, tool="Bash"):
        return self.run_hook("command_guard.py", {
            "tool_name": tool, "tool_input": {"command": command}, "cwd": "/work/alpha",
        })

    def assert_silent(self, result):
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def assert_override_log(self, name, reason, calls):
        path = self.home / ".claude" / name
        row, = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(set(row), {"timestamp", "cwd", "reason", "calls"})
        self.assertTrue(row["timestamp"])
        self.assertEqual((row["cwd"], row["reason"], row["calls"]), ("/work/alpha", reason, calls))


class CommandGuardTests(InstalledCommandGuardCase):
    tools = ("ghx.py", "codex_run.py")

    def test_combines_refusals_in_policy_order(self):
        (self.home / ".claude" / "local" / "machine.json").write_text(
            json.dumps({"gh_accounts": {"default": "fixture-login"}}), encoding="utf-8",
        )
        flag = "-" * 2
        command = f"gh pr list; codex exec {flag}sandbox workspace-write -"
        result = self.invoke(command)
        self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
        github, codex = result.stderr.split("\n\n")
        self.assertTrue(github.startswith("gh-account-guard:"))
        self.assertTrue(codex.startswith("codex-run-guard:"))
        self.assertIn(f'"{(self.folder / "tools" / "ghx.py").as_posix()}" pr list', github)
        self.assertIn(f'"{(self.folder / "tools" / "codex_run.py").as_posix()}" exec', codex)

        result = self.invoke(command + " # plain-gh-ok: fixture")
        self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
        self.assertTrue(result.stderr.startswith("codex-run-guard:"))
        self.assert_override_log("plain-gh-log.jsonl", "fixture", ["pr list"])

    def test_no_candidate_is_silent(self):
        self.assert_silent(self.invoke("git status; echo done"))

    def test_imports_only_the_matching_policy(self):
        payload = {"tool_name": "Bash", "tool_input": {"command": "gh pr list"}}
        script = (
            "import json, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import command_guard\n"
            "status = command_guard.main()\n"
            "print(json.dumps([name for name, _ in command_guard.POLICIES if name in sys.modules]))\n"
            "raise SystemExit(status)\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script, str(HOOK_DIR)],
            input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8",
            env=dict(os.environ, CLAUDE_HOOKS_HOME=str(self.home)), timeout=scaled(10), check=False,
        )
        self.assertEqual((result.returncode, result.stderr), (0, ""), result.stdout)
        self.assertEqual(json.loads(result.stdout), ["gh_account_guard"])

    def test_browser_names_match_dispatch_patterns(self):
        from browser_guard import BROWSERS
        from command_guard import CANDIDATE, POLICIES

        browser_pattern = dict(POLICIES)["browser_guard"]
        for name in sorted(BROWSERS):
            with self.subTest(name=name):
                self.assertIsNotNone(CANDIDATE.search(name))
                self.assertIsNotNone(browser_pattern.search(name))

    def test_policy_error_fails_open(self):
        from command_guard import run_policies

        with mock.patch("gh_account_guard.check", side_effect=ValueError), mock.patch("sys.stderr", new_callable=io.StringIO) as errors:
            result = run_policies("gh pr list", "Bash", {}, self.home)
        self.assertEqual(result, 0)
        self.assertEqual(errors.getvalue(), "command_guard: gh_account_guard internal error ValueError\n")

    def test_malformed_payloads_are_silent(self):
        for raw in ("", "not json", "[]", "{}", '{"tool_name": "Write"}',
                    '{"tool_name": "Bash", "tool_input": {"command": 42}}',
                    '{"tool_name": "PowerShell", "tool_input": []}'):
            with self.subTest(raw=raw):
                self.assert_silent(self.run_hook("command_guard.py", raw=raw))


class CodexRunGuardTests(InstalledCommandGuardCase):
    tools = ("codex_run.py",)

    def assert_refused(self, result, *kinds):
        flag = "-" * 2
        wrapper = (self.folder / "tools" / "codex_run.py").as_posix()
        replacements = {
            "exec": f'  python "{wrapper}" exec {flag}repo <repo> {flag}prompt <brief file> {flag}out <report file> {flag}log <log file>',
            "resume": (
                f'  python "{wrapper}" resume <session id, or {flag}last> {flag}prompt <file> {flag}out <file> '
                f"{flag}log <file>   (run it from the task's worktree; resume has no {flag}repo)"
            ),
        }
        self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
        self.assertTrue(result.stderr.startswith("codex-run-guard: blocked a direct codex exec."))
        self.assertEqual([line for line in result.stderr.splitlines() if line.startswith("  python ")],
                         [replacements[kind] for kind in kinds])
        self.assertIn("# raw-codex-ok: <reason>", result.stderr)

    def test_resume_after_arithmetic_shift(self):
        flag = "-" * 2
        self.assert_refused(self.invoke(f"echo $((1<<2))\ncodex exec resume {flag}last"), "resume")

    def test_write_sandbox_calls(self):
        flag = "-" * 2
        for tool, command in (
            ("Bash", f"codex exec - -C /work/alpha -m fixture-model {flag}sandbox workspace-write {flag}output-last-message out.md < brief.md"),
            ("Bash", f'codex exec {flag}full-auto "do it"'),
            ("Bash", 'codex exec -c sandbox_mode="workspace-write" -'),
            ("Bash", "codex -m fixture-model exec -s danger-full-access -"),
            ("Bash", f"timeout 600 codex exec {flag}sandbox workspace-write -"),
            ("PowerShell", f'codex exec {flag}sandbox workspace-write - ; "exit $LASTEXITCODE"'),
            ("Bash", f"coproc codex exec {flag}full-auto x"),
            ("Bash", f"codex.exe e {flag}sandbox=workspace-write -"),
            ("Bash", f"codex.cmd {flag}model=fixture-model exec -s=danger-full-access -"),
            ("PowerShell", f"codex.ps1 exec {flag}config 'sandbox_mode = \"workspace-write\"' -"),
            ("Bash", f"codex exec {flag}dangerously-bypass-approvals-and-sandbox -"),
            ("Bash", f"codex exec {flag}yolo -"),
        ):
            with self.subTest(tool=tool, command=command):
                self.assert_refused(self.invoke(command, tool), "exec")

    def test_resume_calls(self):
        flag = "-" * 2
        for command in (
            f"codex exec resume {flag}last - < fix.md",
            'codex exec resume 0123-abcd -c sandbox_mode="workspace-write" -',
            f'codex exec {flag}json -o out.md resume {flag}last "fix"',
            f"codex exec {flag}output-last-message out.md resume 0123-abcd -",
            f"codex exec {flag}color never {flag}output-schema schema.json {flag}add-dir src resume {flag}last",
            f"codex exec {flag}fixture-option value resume {flag}last -",
            f"codex {flag}enable foo exec resume {flag}last",
            f"codex exec {flag}disable a {flag}enable b resume {flag}last",
            f"codex exec {flag}remote fixture {flag}remote-auth-token-env FIXTURE_TOKEN resume {flag}last",
            f"codex exec {flag}local-provider fixture {flag}thread-source x {flag}cyber-access-program fixture resume 0123",
        ):
            with self.subTest(command=command):
                self.assert_refused(self.invoke(command), "resume")
        self.assert_refused(
            self.invoke(f"codex exec {flag}full-auto -; codex exec resume {flag}last; codex exec -s workspace-write -"),
            "exec", "resume",
        )

    def test_allowed_calls(self):
        flag = "-" * 2
        for command in (
            f'codex exec {flag}skip-git-repo-check -m fixture-model "reply pong"',
            f'codex exec {flag}skip-git-repo-check -m fixture-model "resume the story"',
            f"codex exec {flag}sandbox read-only -", "codex exec", "codex", "codex login",
            f"codex exec {flag}enable foo {flag}sandbox read-only - < review.md",
            "codex logout", "codex resume", "codex mcp", "codex apply", "codex completion", "codex debug",
            f"codex {flag}version", f"codex exec {flag}help", f"codex exec {flag}full-auto -h",
            f"python tools/codex_run.py exec {flag}repo . {flag}prompt b.md {flag}out o.md {flag}log l.log",
            f"ssh host 'codex exec {flag}full-auto x'", f"wsl -e codex exec {flag}full-auto x",
            f'echo "codex exec {flag}full-auto"', 'grep -n "codex exec" notes.md',
            f"cat <<'EOF'\ncodex exec {flag}full-auto x\nEOF",
            f"codex.txt exec {flag}full-auto -",
        ):
            with self.subTest(command=command):
                self.assert_silent(self.invoke(command))

    def test_override_logs_only_refused_arguments(self):
        flag = "-" * 2
        arguments = f"exec {flag}full-auto -"
        self.assert_silent(self.invoke("codex login # raw-codex-ok: fixture"))
        self.assertFalse((self.home / ".claude" / "raw-codex-log.jsonl").exists())
        self.assert_silent(self.invoke(f"printf ready; codex {arguments} # raw-codex-ok: fixture"))
        self.assert_override_log("raw-codex-log.jsonl", "fixture", [arguments])
        self.assert_refused(self.invoke(f"codex {arguments} # raw-codex-ok:    "), "exec")

    def test_without_installed_runner(self):
        self.configure(())
        self.assert_silent(self.invoke("codex exec -s workspace-write -"))


class BrowserGuardTests(InstalledCommandGuardCase):
    tools = ("render_design.py",)
    flags = tuple("-" * 2 + name for name in (
        "disable-extensions", "disable-default-apps", "disable-component-update",
        "disable-component-extensions-with-background-pages", "user-data-dir",
    ))

    def assert_refused(self, result, missing):
        wrapper = (self.folder / "tools" / "render_design.py").as_posix()
        self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
        self.assertTrue(result.stderr.startswith("browser-guard: blocked a hand-started headless browser."))
        self.assertIn(f'  python "{wrapper}" <file or URL> {"-" * 2}out <folder>', result.stderr)
        self.assertIn("Missing here: " + " ".join(missing) + "\n", result.stderr)
        self.assertIn("# raw-browser-ok: <reason>", result.stderr)

    def test_powershell_here_string_with_unfinished_substitution(self):
        command = '@"\n$(foo\n"@\nchrome.exe --headless --screenshot x'
        self.assert_refused(self.invoke(command, "PowerShell"), self.flags)

    def test_incomplete_launches(self):
        flag = "-" * 2
        for tool, command, missing in (
            ("Bash", f'"/c/Program Files/Google/Chrome/Application/chrome.exe" {flag}headless {flag}disable-gpu {flag}print-to-pdf=out.pdf page.html', self.flags),
            ("PowerShell", r'$chrome = "C:\Program Files\Google\Chrome\Application\chrome.exe"; '
             f'& $chrome {flag}headless=new {flag}print-to-pdf="$pdf" "file:///work/alpha/page.html"', self.flags),
            ("PowerShell", f"Start-Process msedge -ArgumentList '{flag}headless','{flag}screenshot=shot.png','https://example.test'", self.flags),
            ("Bash", f"google-chrome {flag}headless {flag}dump-dom https://example.test", self.flags),
            ("Bash", f"chromium {flag}remote-debugging-port=9222 {flag}user-data-dir=/tmp/x", self.flags[:-1]),
            ("Bash", f'"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" {flag}headless {flag}screenshot', self.flags),
            ("Bash", rf"/Applications/Microsoft\ Edge.app/Contents/MacOS/Microsoft\ Edge {flag}headless", self.flags),
            ("Bash", f"coproc chromium-browser {flag}dump-dom https://example.test", self.flags),
            ("Bash", f"msedge {flag}headless {' '.join(self.flags[:-1])}", self.flags[-1:]),
            ("Bash", f"msedge {flag}headless {' '.join(self.flags)}", self.flags[-1:]),
        ):
            with self.subTest(tool=tool, command=command):
                self.assert_refused(self.invoke(command, tool), missing)

    def test_allowed_calls(self):
        flag = "-" * 2
        flags = " ".join(self.flags[:-1])
        for tool, command in (
            ("Bash", f'"/c/Program Files/Google/Chrome/Application/chrome.exe" {flag}headless {flags} {flag}user-data-dir=/tmp/x'),
            ("PowerShell", f"Start-Process msedge -ArgumentList '{flag}headless',"
             + ",".join(f"'{word}'" for word in (*self.flags[:-1], f"{flag}user-data-dir=profile"))),
            ("Bash", "chrome.exe https://example.test"),
            ("PowerShell", "start msedge https://example.test"),
            ("Bash", f"python tools/render_design.py page.html {flag}out shots {flag}pdf"),
            ("Bash", "npx playwright test"),
            ("Bash", f'echo "chrome.exe {flag}headless"'),
            ("Bash", f'grep -rn "chrome.exe {flag}headless" docs'),
            ("Bash", f"cat chrome {flag}headless"),
            ("Bash", f"sed chrome {flag}headless"),
            ("Bash", f"git log chrome {flag}headless"),
            ("Bash", f"ssh host 'google-chrome {flag}headless {flag}dump-dom https://example.test'"),
            ("Bash", f"node script.js {flag}headless"),
            ("Bash", f"cat <<'EOF'\nchrome {flag}headless\nEOF"),
        ):
            with self.subTest(tool=tool, command=command):
                self.assert_silent(self.invoke(command, tool))

    def test_launches_require_their_own_flags(self):
        flag = "-" * 2
        safety = " ".join(self.flags[:-1]) + f" {self.flags[-1]}=/tmp/profile"
        unsafe = f"chrome {flag}headless {flag}print-to-pdf=o.pdf x.html"
        self.assert_refused(self.invoke(f"chrome {safety}; {unsafe}"), self.flags)
        self.assert_silent(self.invoke(f"chrome {flag}headless {safety}; {unsafe} {safety}"))
        self.assert_refused(self.invoke(f'CHROME=chrome; OPTIONS="{safety}"; "$CHROME" {flag}headless'), self.flags)

    def test_launcher_targets_and_test_runners(self):
        flag = "-" * 2
        for tool, command in (
            ("Bash", f"nohup pytest {flag}headless {flag}browser chrome"),
            ("Bash", f"npx cypress run {flag}headless {flag}browser chrome"),
            ("Bash", f"python helper.py {flag}headless {flag}browser msedge"),
            ("Bash", f'"$program" {flag}headless; pytest {flag}browser chrome'),
            ("Bash", f'"$program" {flag}headless; pytest {flag}browser=/fixture/chrome'),
            ("PowerShell", f"Start-Process -FilePath pytest -ArgumentList '{flag}headless','{flag}browser','chrome'"),
            ("PowerShell", f"Start-Process -WorkingDirectory chrome pytest -ArgumentList '{flag}headless'"),
        ):
            with self.subTest(tool=tool, command=command):
                self.assert_silent(self.invoke(command, tool))
        for tool, command in (
            ("Bash", f"nohup google-chrome {flag}headless {flag}dump-dom https://example.test &"),
            ("PowerShell", f"Start-Process -FilePath msedge -ArgumentList '{flag}headless'"),
            ("Bash", f"open -a 'Google Chrome' {flag}args {flag}headless"),
            ("Bash", f"open {flag}headless chrome"),
            ("Bash", f"python helper.py {flag}out render_design.py; google-chrome {flag}headless {flag}dump-dom https://example.test"),
        ):
            with self.subTest(tool=tool, command=command):
                self.assert_refused(self.invoke(command, tool), self.flags)

    def test_browser_fallback_checks_arguments_after_the_name(self):
        flag = "-" * 2
        command = rf'find . -name "*.html" -exec chrome {flag}headless {flag}print-to-pdf=o.pdf {{}} \;'
        self.assert_refused(self.invoke(command), self.flags)
        for command in (
            "find . -name chrome -print",
            f"ls chrome {flag}headless-notes.txt",
            f"nohup pytest {flag}browser chrome {flag}headless",
        ):
            with self.subTest(command=command):
                self.assert_silent(self.invoke(command))

    def test_launcher_positional_target_after_parameter_values(self):
        flag = "-" * 2
        for arguments in (
            f"'{flag}headless','{flag}remote-debugging-port=9222'",
            f"'{flag}headless', '{flag}remote-debugging-port=9222'",
            f"@( '{flag}headless', '{flag}remote-debugging-port=9222' )",
        ):
            with self.subTest(arguments=arguments):
                command = f"Start-Process -WorkingDirectory fixture -ArgumentList {arguments} chrome"
                self.assert_refused(self.invoke(command, "PowerShell"), self.flags)
        self.assert_silent(self.invoke("Start-Process -ArgumentList 'a','b' notepad", "PowerShell"))
        self.assert_silent(self.invoke(
            f"Start-Process -ArgumentList '{flag}headless' -FilePath notepad chrome", "PowerShell",
        ))
        self.assert_refused(self.invoke(
            f"Start-Process -Args '{flag}headless','{flag}print-to-pdf=o.pdf' chrome", "PowerShell",
        ), self.flags)
        self.assert_silent(self.invoke("Start-Process -Args 'a','b' notepad", "PowerShell"))
        self.assert_refused(self.invoke(
            f"Start-Process -AR '{flag}headless' -FiLe chrome", "PowerShell",
        ), self.flags)
        self.assert_silent(self.invoke(
            f"Start-Process -Arg '{flag}headless' -File notepad chrome", "PowerShell",
        ))
        self.assert_refused(self.invoke(f"open chrome {flag}headless"), self.flags)

    def test_start_process_space_joined_argument_list(self):
        flag = "-" * 2
        safety = " ".join(self.flags[:-1])
        for command, missing in (
            (f'Start-Process chrome -ArgumentList "{flag}headless {flag}screenshot=x.png https://example.test"', self.flags),
            (rf"""Start-Process 'C:\Fixture Files\Browser\chrome.exe' -ArgumentList "{flag}headless {flag}remote-debugging-port=9222" """, self.flags),
            (rf'Start-Process msedge -ArgumentList "{flag}user-data-dir=C:\fixture {flag}headless {flag}print-to-pdf=o.pdf p.html"', self.flags[:-1]),
            (f"""Start-Process chrome -Args '{flag}headless {flag}user-agent="fixture {safety}"'""", self.flags),
        ):
            with self.subTest(command=command):
                self.assert_refused(self.invoke(command, "PowerShell"), missing)
        for arguments in (
            '"https://example.test"',
            f'"{flag}new-window https://example.test"',
            f"""'{flag}user-agent="fixture {flag}headless"'""",
            rf"""'{flag}headless {safety} {flag}user-data-dir="C:\fixture profile" {flag}screenshot=x.png'""",
        ):
            with self.subTest(arguments=arguments):
                self.assert_silent(self.invoke(f"Start-Process chrome -ArgumentList {arguments}", "PowerShell"))

    def test_start_process_positional_argument_list(self):
        flag = "-" * 2
        for command in (
            f'Start-Process chrome "{flag}headless {flag}screenshot=x.png https://example.test"',
            f'Start-Process -FilePath chrome "{flag}headless {flag}screenshot=x.png https://example.test"',
            f"Start-Process msedge '{flag}headless {flag}print-to-pdf=o.pdf p.html'",
            f"Start-Process chrome -WorkingDirectory fixture '{flag}headless {flag}dump-dom https://example.test'",
            f"Start-Process -FilePath:chrome {flag}headless",
        ):
            with self.subTest(command=command):
                self.assert_refused(self.invoke(command, "PowerShell"), self.flags)
        safety = " ".join(self.flags[:-1]) + f" {self.flags[-1]}=profile"
        for command in (
            'Start-Process chrome "https://example.test"',
            f'Start-Process chrome "{flag}headless {safety} {flag}screenshot=x.png p.html"',
            f"Start-Process -FilePath fixture.exe '{flag}headless {flag}browser chrome'",
        ):
            with self.subTest(command=command):
                self.assert_silent(self.invoke(command, "PowerShell"))

    def test_expands_only_visible_literal_option_assignments(self):
        flag = "-" * 2
        four = " ".join(self.flags[:-1])
        safety = four + f" {self.flags[-1]}=/tmp/profile"
        command = f"chrome {flag}headless {flag}print-to-pdf=o.pdf $OPTS x.html"
        self.assert_silent(self.invoke(f"OPTS='{safety}'; {command}"))
        self.assert_refused(self.invoke(f"OPTS='{four}'; {command}"), self.flags[-1:])
        self.assert_refused(self.invoke(f'OPTS="$(printf %s \'{safety}\')"; {command}'), self.flags)
        self.assert_refused(self.invoke(f"{command}; OPTS='{safety}'"), self.flags)
        self.assert_refused(self.invoke(f"OPTS='{safety}'; {command}; OPTS='{four}'; {command}"), self.flags[-1:])
        literal_reference = command.replace("$OPTS", "'$OPTS'")
        self.assert_refused(self.invoke(f"OPTS='{safety}'; {literal_reference}"), self.flags)
        self.assert_silent(self.invoke(f"PROFILE={self.flags[-1]}=/tmp/profile; chrome {flag}headless {four} $PROFILE"))
        braced = "$" + "{OPTS}"
        self.assert_silent(self.invoke(f'OPTS="{safety}"; {command.replace("$OPTS", braced)}'))
        for variable in ('"$OPTS"', f'"{braced}"'):
            self.assert_refused(self.invoke(f'OPTS="{safety}"; {command.replace("$OPTS", variable)}'), self.flags)
        array = "$" + "{OPTS[@]}"
        for variable in (array, f'"{array}"'):
            self.assert_silent(self.invoke(f"OPTS=({safety}); {command.replace('$OPTS', variable)}"))
        self.assert_refused(self.invoke(f"OPTS=('{safety}'); {command.replace('$OPTS', array)}"), self.flags)
        items = ", ".join(f"'{word}'" for word in (*self.flags[:-1], f"{self.flags[-1]}=profile"))
        self.assert_silent(self.invoke(f"$opts = @({items}); & chrome {flag}headless @OPTS", "PowerShell"))
        self.assert_silent(self.invoke(f"$opts = {items}; & chrome {flag}headless $opts", "PowerShell"))
        self.assert_refused(self.invoke(f'$opts = "{safety}"; & chrome {flag}headless "$opts"', "PowerShell"), self.flags)
        self.assert_refused(self.invoke(f"$opts = '{safety}'; & chrome {flag}headless $opts", "PowerShell"), self.flags)
        self.assert_refused(self.invoke(f"$opts = '{safety}'.Split(' '); & chrome {flag}headless @opts", "PowerShell"), self.flags)
        self.assert_refused(self.invoke(f'$opts = @({items}); & chrome {flag}headless "$opts"', "PowerShell"), self.flags)

    def test_only_standalone_assignments_are_trusted(self):
        flag = "-" * 2
        safety = " ".join(self.flags[:-1]) + f" {self.flags[-1]}=/tmp/profile"
        assignment = f"OPTS='{safety}'"
        launch = f"chrome {flag}headless {flag}print-to-pdf=o.pdf $OPTS x.html"
        for command in (
            f'[ -n "$X" ] && {assignment}; {launch}',
            f'[ -n "$X" ] || # conditional\n{assignment}; {launch}',
            f"{assignment} && {launch}",
            f"true | {assignment}; {launch}",
            f"(echo ready; {assignment}); {launch}",
            f"{{ echo ready; {assignment}; }}; {launch}",
            f"if true; then echo ready; {assignment}; fi; {launch}",
            f"for item in a; do echo ready; {assignment}; done; {launch}",
            f"fixture() {{ echo ready; {assignment}; }}; fixture; {launch}",
            f"fixture() if true; then echo ready; {assignment}; fi; fixture; {launch}",
            f"(case \"$X\" in fixture) echo ready ;; esac; {assignment}); {launch}",
            f"export {assignment}; {launch}",
            f"local {assignment}; {launch}",
            f"declare {assignment}; {launch}",
            f"readonly {assignment}; {launch}",
            f"{assignment}; unset OPTS; {launch}",
            f"{assignment}; true && OPTS=fixture; {launch}",
            f"{assignment}; if true; then OPTS=fixture; fi; {launch}",
        ):
            with self.subTest(command=command):
                self.assert_refused(self.invoke(command), self.flags)
        self.assert_silent(self.invoke(f"{assignment}; {launch}"))
        self.assert_silent(self.invoke(f"{assignment} # fixture\n{launch}"))
        self.assert_silent(self.invoke(f"if true; then echo ready; fi; {assignment}; {launch}"))

        items = ", ".join(f"'{word}'" for word in (*self.flags[:-1], f"{self.flags[-1]}=profile"))
        assignment = f"$opts = @({items})"
        launch = f"& chrome {flag}headless @opts"
        self.assert_refused(self.invoke(f"if ($fixture) {{ {assignment} }}; {launch}", "PowerShell"), self.flags)
        self.assert_refused(self.invoke(f"{assignment}; Remove-Variable -Name Opts; {launch}", "PowerShell"), self.flags)
        self.assert_silent(self.invoke(f"{assignment}; {launch}", "PowerShell"))

    def test_variable_launches(self):
        flag = "-" * 2
        braced = "$" + "{CHROME}"
        for tool, assignment, prefix in (
            ("Bash", 'CHROME="/c/Program Files/Google/Chrome/Application/chrome.exe"', ""),
            ("PowerShell", r'$CHROME = "C:\Program Files\Google\Chrome\Application\chrome.exe"', "& "),
        ):
            for variable in ("$CHROME", '"$CHROME"', braced, f'"{braced}"'):
                with self.subTest(tool=tool, variable=variable):
                    command = f"{assignment}; {prefix}{variable} {flag}headless {flag}print-to-pdf=o.pdf p.html"
                    self.assert_refused(self.invoke(command, tool), self.flags)

    def test_override_logs_only_refused_segments(self):
        flag = "-" * 2
        segment = f"Start-Process msedge -ArgumentList '{flag}headless','{flag}screenshot=shot.png'"
        self.assert_silent(self.invoke("msedge https://example.test # raw-browser-ok: fixture"))
        self.assertFalse((self.home / ".claude" / "raw-browser-log.jsonl").exists())
        self.assert_silent(self.invoke(f"Write-Output ready; {segment} # raw-browser-ok: fixture", "PowerShell"))
        self.assert_override_log("raw-browser-log.jsonl", "fixture", [segment])
        self.assert_refused(self.invoke(segment + " # raw-browser-ok:   ", "PowerShell"), self.flags)

    def test_without_installed_renderer(self):
        self.configure(())
        self.assert_silent(self.invoke(f"chromium {'-' * 2}headless"))


class HeredocWriteGuardTests(InstalledCommandGuardCase):
    def invoke(self, command, tool="Bash", session_id=None):
        if session_id is None:
            return super().invoke(command, tool)
        return self.run_hook("command_guard.py", {
            "tool_name": tool, "tool_input": {"command": command}, "cwd": "/work/alpha", "session_id": session_id,
        })

    def assert_refused(self, result, kind):
        self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
        self.assertTrue(result.stderr.startswith("heredoc-write-guard:"), result.stderr)
        self.assertIn(kind, result.stderr.splitlines()[0])
        self.assertIn("Write tool", result.stderr)
        self.assertIn("# heredoc-write-ok: <reason>", result.stderr)

    def read_refusal_row(self):
        path = self.home / ".claude" / "heredoc-write-refused.jsonl"
        row, = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        return row

    def test_bash_refusal_log(self):
        result = self.invoke("cat > notes.md <<'EOF'\nx\nEOF", session_id="fixture")
        self.assert_refused(result, "heredoc to a file")
        row = self.read_refusal_row()
        self.assertEqual(set(row), {"timestamp", "cwd", "session", "tool", "kinds", "calls"})
        self.assertEqual(datetime.datetime.fromisoformat(row["timestamp"]).utcoffset(), datetime.timedelta(0))
        self.assertEqual((row["cwd"], row["session"], row["tool"]), ("/work/alpha", "fixture", "Bash"))
        self.assertEqual(row["kinds"], ["heredoc to a file"])
        self.assertEqual(row["calls"], ["cat > notes.md (heredoc)"])

    def test_powershell_refusal_log(self):
        result = self.invoke("@'\nx\n'@ | Set-Content notes.md", "PowerShell", session_id=1)
        self.assert_refused(result, "here-string to a file")
        row = self.read_refusal_row()
        self.assertEqual(row["tool"], "PowerShell")
        self.assertIsNone(row["session"])

    def test_allowed_and_overridden_commands_do_not_log_refusals(self):
        path = self.home / ".claude" / "heredoc-write-refused.jsonl"
        self.assert_silent(self.invoke("git commit -q -F - <<'EOF'\nsubject\nEOF"))
        self.assertFalse(path.exists())
        self.assert_silent(self.invoke("cat > .scratch/x.py <<'EOF'\nx\nEOF\n# heredoc-write-ok: fixture"))
        self.assertFalse(path.exists())
        self.assert_override_log("heredoc-write-log.jsonl", "fixture", ["cat > .scratch/x.py (heredoc)"])

    def test_unwritable_refusal_log_keeps_refusal(self):
        command = "cat > notes.md <<'EOF'\nx\nEOF"
        expected = self.invoke(command)
        self.assert_refused(expected, "heredoc to a file")
        self.configure(self.tools)
        (self.home / ".claude" / "heredoc-write-refused.jsonl").mkdir()
        result = self.invoke(command)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (2, "", expected.stderr))

    def check_table(self, rows):
        for tool, command, kind in rows:
            with self.subTest(tool=tool, command=command):
                result = self.invoke(command, tool)
                if kind is None:
                    self.assert_silent(result)
                else:
                    self.assert_refused(result, kind)

    def test_bash_heredoc_outputs(self):
        self.check_table(("Bash", header + "\nprint(1)\nEOF\n", "heredoc to a file") for header in (
            "cat > .scratch/x.py <<'EOF'", "cat <<EOF > notes.md", "cat >> notes.md <<'EOF'",
            "tee .scratch/x.py <<'EOF' >/dev/null", "tee -a notes.md <<EOF", 'sort <<"EOF" > notes.md',
            "python - <<'EOF' > out.txt", "cat <<EOF 1>notes.md", "cat <<EOF >| notes.md",
            "cat <<EOF &> notes.md", "cat <<EOF &>>notes.md",
            f"tee {'-' * 2} -fixture <<EOF",
        ))
        self.check_table((
            ("Bash", "cat <<-'EOF' > notes.md\n\ttext\n\tEOF", "heredoc to a file"),
            ("Bash", 'echo "$(cat <<EOF > notes.md\ntext\nEOF\n)"', "heredoc to a file"),
            ("Bash", "cat <<EOF >& notes.md\nx\nEOF", "heredoc to a file"),
            ("Bash", "cat <<EOF >&2\nx\nEOF", None),
            ("Bash", "cat <<EOF >&9\nx\nEOF", None),
            ("Bash", "cat <<EOF >&-\nx\nEOF", None),
        ))
        self.check_table(("Bash", header + "\nalpha\nEOF", None) for header in (
            "cat <<'EOF' 3>notes.md", "python tool.py <<'EOF' 2>run.log", "sort <<EOF 2>/dev/null",
            "cat <<EOF > /dev/stdout", "cat <<EOF >| /dev/stderr", "tee /dev/null <<EOF",
        ))

    def test_bash_heredoc_pipelines(self):
        self.check_table(("Bash", header + "\nhello\nEOF", "heredoc to a file") for header in (
            "cat <<'EOF' | tee notes.md",
            "cat <<EOF | sudo tee -a notes.md >/dev/null",
            "cat <<EOF | sort | tee notes.md",
            "cat <<EOF | sort | grep hello > notes.md",
        ))
        self.check_table((
            "Bash", header + "\nopen('f', 'w').write('x')\nEOF", "interpreter heredoc that writes files",
        ) for header in (
            "cat <<'EOF' | python -", "cat <<'EOF' | sed s/a/b/ | python -",
            "cat <<'EOF' | tee notes.md | python -", "cat <<'EOF' | git commit -F - | python -",
        ))
        flag = "-" * 2
        self.check_table(("Bash", command, None) for command in (
            "cat <<'EOF' | grep hello\nhello\nEOF",
            "cat <<'EOF' | git commit -F -\nsubject\nEOF",
            f"cat <<'EOF' | gh pr create {flag}body-file -\nbody\nEOF",
            "cat <<'EOF' | tee /dev/null\nhello\nEOF",
            "cat <<'EOF' | tee /dev/stdout\nhello\nEOF",
            "cat <<'EOF' | grep a | python -\nprint('a')\nEOF",
            "cat <<EOF || tee notes.md\nhello\nEOF",
            "cat <<EOF | sort < fixture.txt | tee notes.md\nhello\nEOF",
        ))

    def test_bash_group_heredoc_outputs(self):
        self.check_table(("Bash", command, "heredoc to a file") for command in (
            "{ cat <<EOF\nhello\nEOF\n} > notes.md",
            "( cat <<EOF\nhello\nEOF\n) > notes.md",
            "{ cat <<'EOF'\nx\nEOF\n} | tee notes.md",
            "( cat <<EOF\nx\nEOF\n) >> notes.md",
            "{ cat <<EOF\nx\nEOF\n} 1>| notes.md",
            "( cat <<EOF\nx\nEOF\n) &>> notes.md",
            "{ (cat <<EOF\nx\nEOF\n); } > notes.md",
            "{ cat <<EOF\nbody\nEOF\n} | sort > notes.md",
            "{ cat <<EOF\nbody\nEOF\n} | sort | tee notes.md",
            "{ cat <<EOF\nx\nEOF\n} >& notes.md",
            "{ (echo hi); cat <<EOF\nx\nEOF\n} > notes.md",
        ))
        self.check_table(("Bash", command, None) for command in (
            "{ cat <<EOF\nx\nEOF\n} 2>err.log",
            "( cat <<EOF\nx\nEOF\n)",
            "{ cat <<EOF\nx\nEOF\n} > /dev/null",
            "{ git commit -F - <<EOF\nsubject\nEOF\n} > log.txt",
            "{ cat <<EOF | git commit -F -\nsubject\nEOF\n} > log.txt",
            "{ cat <<EOF\nx\nEOF\n} | tee /dev/stdout",
            "{ cat <<EOF\nx\nEOF\n}; tee notes.md",
            "{ cat <<EOF\nbody\nEOF\n} | sort | grep b",
            "(echo hi) ; cat <<EOF\nx\nEOF",
        ))

    def test_interpreter_heredocs(self):
        self.check_table((
            "Bash", f"{header}\n{body}\nEOF", "interpreter heredoc that writes files",
        ) for header, body in (
            ("python - <<'EOF'", "from pathlib import Path\np = Path('a.css'); s = p.read_text(encoding='utf-8')\n"
             "p.write_text(s.replace('a', 'b'), encoding='utf-8')"),
            ("python3 - <<'EOF'", "open('a.txt', 'w').write('x')"),
            ("python - <<'EOF'", "f = open('a.txt', 'r+')\nf.write('x')"),
            ("python <<EOF", "open('a.txt', 'rb+')"),
            ("python <<EOF", "open('a.txt', '+r')"),
            ("python <<EOF", "open('a.txt', mode='r+')"),
            ("python3.11 - alpha <<EOF", 'open("a.txt", mode="wb")'),
            ("py <<EOF", "p.open('a+')"),
            ("python <<EOF", "files.open('a.txt', 'x')"),
            ("python.exe <<EOF", "os.rename('a', 'b')"),
            ("uv run python <<EOF", "shutil.copy2('a', 'b')"),
            ("node <<EOF", "require('fs').appendFile('a', 'b', () => {})"),
        ))

    def test_multiline_interpreter_arguments(self):
        self.check_table((tool, command, f"multi-line {kind} that writes files") for tool, command, kind in (
            ("Bash", 'cd alpha && python -c "\nfrom pathlib import Path\nPath(\'b.md\').write_text(\'x\')"', "python -c"),
            ("Bash", 'node -e "\nrequire(\'fs\').writeFileSync(\'a\', \'b\')"', "node -e"),
            ("Bash", 'node -r fixture -e "\nrequire(\'fs\').writeFileSync(\'a\', \'b\')"', "node -e"),
            ("PowerShell", 'python -c "\nfrom pathlib import Path\nPath(\'b.md\').write_text(\'x\')"', "python -c"),
            ("PowerShell", 'uv run python.exe -X utf8 -c "\nopen(\'a\', \'x\')"', "python -c"),
            ("PowerShell", 'python -c "\nopen(`"a`", `"w`")"', "python -c"),
            ("PowerShell", "python -c '\nopen(''a'', ''w'')'", "python -c"),
            ("Bash", 'py -3.11 -c "\nos.replace(\'a\', \'b\')"', "python -c"),
        ))

    def test_powershell_here_string_writes(self):
        self.check_table(("PowerShell", command, "here-string to a file") for command in (
            "@'\ntext\n'@ | Set-Content -Encoding utf8 notes.md",
            "Add-Content -Path notes.md -Encoding utf8 -Value @'\ntext\n'@",
            '[IO.File]::WriteAllText(\'notes.md\', @"\ntext\n"@)',
            "[System.IO.File]::WriteAllLines('notes.md', @'\ntext\n'@)",
            "[IO.File]::AppendAllText('notes.md', @'\ntext\n'@)",
            "@'\ntext\n'@ |\n Out-File notes.md", "@'\ntext\n'@ >> notes.md",
            "@'\ntext\n'@ | # fixture\nSet-Content notes.md",
            "@'\ntext\n'@ | sc notes.md", "ac notes.md @'\ntext\n'@",
        ))
        self.check_table((
            ("PowerShell", "@'\nopen('notes.md', 'a').write('x')\n'@ | python -", "interpreter here-string that writes files"),
        ))

    def test_powershell_here_string_write_with_odd_quotes(self):
        command = "@'\nit's text\n'@ | Set-Content -Encoding utf8 notes.md"
        self.assert_refused(self.invoke(command, "PowerShell"), "here-string to a file")

    def test_powershell_here_string_variables(self):
        self.check_table(("PowerShell", command, "here-string to a file") for command in (
            "$x = @'\nhi\n'@\nSet-Content f.txt $x",
            "$x = @'\nhi\n'@; $x | Out-File -Encoding utf8 f.txt",
            '$body = @"\nhi\n"@\n[IO.File]::WriteAllText(\'f.txt\', $body)',
            "$x = @'\nhi\n'@\nAdd-Content -Path f.txt -Value $x",
            "$script:x = @'\nhi\n'@; $SCRIPT:X > f.txt",
            "$global:x=@'\nhi\n'@; [System.IO.File]::AppendAllText('f.txt',$global:x)",
            "$x = @'\nhi\n'@; Out-File f.txt -InputObject $x",
            "$x = @'\nhi\n'@; $x = Set-Content -Path f.txt -Value:$x",
        ))
        self.check_table(("PowerShell", command, None) for command in (
            "$code = @'\nusing System;\n'@; Add-Type $code",
            "$msg = @'\nsubject\n'@; git commit -q -m $msg",
            "$x = @'\nhi\n'@; $x = 'one line'; Set-Content f.txt $x",
            "$x = @'\nhi\n'@; $X = 'one line'; $x | Out-File f.txt",
            "$x = @'\nf.txt\n'@; Set-Content $x 'one line'",
            "$x = @'\nf.txt\n'@; Set-Content -Path $x -Value 'one line'",
            "$x = @'\nhi\n'@; Set-Content f.txt '$x'",
            "$x = @'\nf.txt\n'@; Write-Output 'one line' > $x",
            "$x = @'\nopen('f.txt', 'w')\n'@; python -c $x",
        ))

    def test_messages_and_read_only_calls(self):
        flag = "-" * 2
        self.check_table((tool, command, None) for tool, command in (
            ("Bash", "git commit -q -F - <<'EOF'\nsubject\nEOF"),
            ("Bash", 'git commit -m "$(cat <<\'EOF\'\nsubject\nEOF\n)"'),
            ("Bash", f"git tag -a alpha {flag}file=- <<EOF\nsubject\nEOF"),
            ("PowerShell", "git commit -q -m @'\nsubject\n'@"),
            ("Bash", f"gh pr create {flag}title t {flag}body-file - <<'EOF'\nbody\nEOF"),
            ("PowerShell", f"python ghx.py issue comment 3 {flag}body @'\nbody\n'@"),
            ("Bash", "ssh vps 'bash -s' <<'EOF'\ncat > remote.txt <<END\ntext\nEND\nEOF"),
            ("Bash", "python - <<'EOF'\nimport json\nprint(json.load(open('a.json'))['k'])\nEOF"),
            ("Bash", 'python -c "\nprint(\'alpha\')" | sort'),
            ("Bash", 'python -c "open(\'a\',\'w\').write(\'x\')"'),
            ("Bash", 'python -c "print(1)"\nprintf \'p.write_text(x)\''),
            ("Bash", 'node -e "\nconsole.log(\'writeFile(\')"'),
            ("Bash", 'echo "use cat <<EOF to write"'),
            ("Bash", "cat <<'EOF'\nprint(1)\nEOF"),
            ("Bash", "cat <<< 'text' > notes.md"),
            ("Bash", "python - <<'EOF' 2>&1\nimport sys\nsys.stdout.write('alpha')\nEOF"),
            ("Bash", "cat <<EOF >/dev/null | sort > notes.md\ntext\nEOF"),
            ("Bash", "cat <<EOF 3>&4\ntext\nEOF\necho ready > notes.md"),
            ("Bash", "tee -a <<EOF\ntext\nEOF"),
            ("Bash", "python - <<EOF\n# p.write_text('x')\nprint(\"open('a', 'w')\")\nEOF"),
            ("PowerShell", "$code = @'\nusing System;\n'@; Add-Type $code"),
            ("PowerShell", "@'\nprint('alpha')\n'@ | python -"),
            ("PowerShell", "@'\ntext\n'@ > $null; Write-Output ready > notes.md"),
            ("PowerShell", "@'\ntext\n'@ > /dev/stderr"),
            ("PowerShell", "Write-Output \"@'\ntext\n'@ | Set-Content notes.md\""),
        ))
        self.check_table(
            ("Bash", f"{name} <<'EOF'\ncat > notes.md\nEOF", None)
            for name in ("psql", "duckdb", "sqlite3", "mysql", "bash", "sh")
        )

    def test_malformed_input_and_comments(self):
        self.assert_refused(self.invoke("cat > notes.md <<EOF\ntext"), "heredoc to a file")
        self.assert_refused(self.invoke("cat > notes.md <<EOF"), "heredoc to a file")
        self.assert_refused(self.invoke("Set-Content notes.md @'\ntext", "PowerShell"), "here-string to a file")
        self.assert_silent(self.invoke('echo "cat > notes.md <<EOF\ntext'))
        self.assert_silent(self.invoke("# cat > notes.md <<EOF\ntext"))
        self.assert_silent(self.invoke("# Set-Content notes.md @'\ntext", "PowerShell"))

    def test_override_uses_shell_comments(self):
        command = "cat > .scratch/x.py <<'EOF'\n# heredoc-write-ok: body\nprint(1)\nEOF\n"
        self.assert_refused(self.invoke(command), "heredoc to a file")
        self.assert_silent(self.invoke(command + "# heredoc-write-ok: fixture"))
        self.assert_override_log("heredoc-write-log.jsonl", "fixture", ["cat > .scratch/x.py (heredoc)"])

    def test_combines_with_gh_in_policy_order(self):
        self.configure(("ghx.py",))
        (self.home / ".claude" / "local" / "machine.json").write_text(
            json.dumps({"gh_accounts": {"default": "fixture-login"}}), encoding="utf-8",
        )
        result = self.invoke("cat > notes.md <<EOF\ntext\nEOF\ngh pr list")
        self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
        github, heredoc = result.stderr.split("\n\n")
        self.assertTrue(github.startswith("gh-account-guard:"))
        self.assertTrue(heredoc.startswith("heredoc-write-guard:"))

    def test_imports_only_the_matching_policy(self):
        script = (
            "import json, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import command_guard\n"
            "status = command_guard.main()\n"
            "print(json.dumps([name for name, _ in command_guard.POLICIES if name in sys.modules]))\n"
            "raise SystemExit(status)\n"
        )
        for command, modules in (("git status", []), ("gh pr list", ["gh_account_guard"]),
                                 ('python -c "print(1)"\necho ready', [])):
            with self.subTest(command=command):
                payload = {"tool_name": "Bash", "tool_input": {"command": command}}
                result = subprocess.run(
                    [sys.executable, "-c", script, str(HOOK_DIR)],
                    input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8",
                    env=dict(os.environ, CLAUDE_HOOKS_HOME=str(self.home)), timeout=scaled(10), check=False,
                )
                self.assertEqual((result.returncode, result.stderr), (0, ""), result.stdout)
                self.assertEqual(json.loads(result.stdout), modules)


class DefaultBranchCommitGuardTests(InstalledCommandGuardCase):
    git = DestructiveGuardTests.git
    init_repo = DestructiveGuardTests.init_repo
    commit = DestructiveGuardTests.commit
    long = "-" * 2

    def setUp(self):
        super().setUp()
        self.enterContext(update_git_environment(self.home))
        self.enterContext(mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(self.home.parent)}))
        self.base = self.home / "source"
        self.base.mkdir()
        self.init_repo()
        self.origin = self.home / "origin.git"
        self.git("clone", self.long + "bare", "-q", ".", str(self.origin))
        self.clone = self.home / "working clone"
        self.git("clone", "-q", str(self.origin), str(self.clone))
        self.git("remote", "set-head", "origin", "-a", cwd=self.clone)
        self.refused = self.home / ".claude" / "commit-on-default-refused.jsonl"
        self.overrides = self.home / ".claude" / "commit-on-default-log.jsonl"

    def invoke(self, command, tool="Bash", cwd=None):
        return self.run_hook("command_guard.py", {
            "tool_name": tool, "tool_input": {"command": command}, "cwd": str(cwd or self.clone),
            "session_id": "fixture",
        })

    def assert_refused(self, result):
        self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
        self.assertTrue(result.stderr.startswith("default-branch-commit-guard:"), result.stderr)
        self.assertIn(f"- {self.clone.as_posix()}: on main, the default branch of origin\n", result.stderr)
        self.assertIn("git switch -c <type>/<short-name>", result.stderr)
        self.assertIn("git config harness.commitOnDefault allow", result.stderr)
        self.assertIn("# commit-on-default-ok: <reason>", result.stderr)

    def test_refusal_and_log_in_both_shells(self):
        for tool in ("Bash", "PowerShell"):
            self.assert_refused(self.invoke("git commit -m example", tool))
        rows = [json.loads(line) for line in self.refused.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["tool"] for row in rows], ["Bash", "PowerShell"])
        for row in rows:
            self.assertEqual(datetime.datetime.fromisoformat(row["timestamp"]).utcoffset(), datetime.timedelta(0))
            self.assertEqual((row["cwd"], row["session"]), (str(self.clone), "fixture"))
            self.assertEqual(row["calls"], ["commit -m example"])
        self.assertFalse(self.overrides.exists())

    def test_feature_branch_and_detached_head(self):
        self.git("switch", "-qc", "feature", cwd=self.clone)
        self.assert_silent(self.invoke("git commit"))
        self.git("checkout", "-q", self.long + "detach", cwd=self.clone)
        self.assert_silent(self.invoke("git commit"))

    def test_switch_from_detached_head(self):
        self.git("checkout", "-q", self.long + "detach", cwd=self.clone)
        self.assert_refused(self.invoke("git switch main && git commit -m x"))
        self.assert_silent(self.invoke("git switch -c feat/n && git commit -m x"))

    def test_remote_default_and_process_directory(self):
        self.git("update-ref", "refs/remotes/origin/trunk", "HEAD", cwd=self.clone)
        self.git("remote", "set-head", "origin", "trunk", cwd=self.clone)
        self.assert_silent(self.invoke("git commit"))
        self.git("switch", "-qc", "trunk", cwd=self.clone)
        with contextlib.chdir(self.clone):
            result = self.run_hook("command_guard.py", {"tool_name": "Bash", "tool_input": {"command": "git commit"}})
        self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
        self.assertIn(f"- {self.clone.as_posix()}: on trunk, the default branch of origin\n", result.stderr)

    def test_missing_git_and_timeout(self):
        from default_branch_commit_guard import check

        for error in (FileNotFoundError(), subprocess.TimeoutExpired("git", 1.5)):
            with self.subTest(error=error), mock.patch("subprocess.run", side_effect=error):
                self.assertIsNone(check("git commit", "Bash", {"cwd": str(self.clone)}, self.home))
        self.assertFalse(self.refused.exists())

    def test_missing_origin_head_and_outside_worktree(self):
        self.git("symbolic-ref", "-d", "refs/remotes/origin/HEAD", cwd=self.clone)
        for cwd in (self.clone, self.base, self.home, self.origin, self.home / "gone"):
            with self.subTest(cwd=cwd):
                self.assert_silent(self.invoke("git commit", cwd=cwd))

    def test_config_opt_out(self):
        self.git("config", "harness.commitOnDefault", "  AlLoW  ", cwd=self.clone)
        self.assert_silent(self.invoke("git commit"))
        self.assert_refused(self.invoke("git -c harness.commitOnDefault=deny commit"))
        self.assertFalse(self.overrides.exists())

    def test_preview_flags_and_amend(self):
        for option in ("-h", self.long + "dry-run", self.long + "help"):
            with self.subTest(option=option):
                self.assert_silent(self.invoke(f"git commit {option}"))
                self.assert_refused(self.invoke(f"git commit -m '{option}'"))
        self.assert_refused(self.invoke(f"git commit {self.long}amend"))
        self.assert_refused(self.invoke(f"git commit {self.long}message {self.long}dry-run"))
        self.assert_refused(self.invoke(f"git commit {self.long} {self.long}help"))

    def test_directory_options_and_changes(self):
        path = self.clone.as_posix()
        for command, tool in (
            (f'git -C "{path}" -c user.name=Test commit', "Bash"),
            (f'cd "{path}" && git commit', "Bash"),
            (f'pushd "{path}" && git commit', "Bash"),
            (f'Push-Location -LiteralPath "{path}"; git commit', "PowerShell"),
        ):
            with self.subTest(command=command):
                self.assert_refused(self.invoke(command, tool, self.home))
        self.assert_refused(self.invoke("pushd .. && popd && git commit"))
        self.assert_refused(self.invoke("(cd .. && git status); git commit"))
        self.assert_silent(self.invoke('cd "$destination" && git commit'))
        self.assert_silent(self.invoke("pushd missing; git commit"))

    def test_non_switching_commands_keep_default_branch(self):
        for command in (
            "git fetch && git commit -m x", f"git pull {self.long}ff-only && git commit -m x",
            "git remote -v; git commit -m x", "git worktree list; git commit -m x",
            f"git checkout {self.long} a.txt; git commit -m x",
            f"git checkout HEAD {self.long} a.txt; git commit -m x",
            "git rebase origin/main && git commit -m x", f"git switch {self.long}help; git commit",
            "git pull && git commit", "git fetch && git commit", "git clone source && git commit",
            "git worktree add ../other && git commit", "git remote set-head origin -a && git commit",
        ):
            with self.subTest(command=command):
                self.assert_refused(self.invoke(command))
        self.assert_refused(self.invoke("git pull; git add a.txt; git commit -m x", "PowerShell"))
        self.assert_refused(self.invoke("git branch x; git commit; git switch x"))

    def test_switch_to_default_from_feature(self):
        self.git("switch", "-qc", "feat/x", cwd=self.clone)
        self.assert_silent(self.invoke("git fetch && git commit -m x"))
        for tool in ("Bash", "PowerShell"):
            for action in ("switch main", "checkout main"):
                with self.subTest(tool=tool, action=action):
                    self.assert_refused(self.invoke(f"git {action} && git commit -m x", tool))

    def test_switch_away_from_default(self):
        self.git("branch", "other", cwd=self.clone)
        self.assert_silent(self.invoke("git checkout -b feat/y; git commit -m x", "PowerShell"))
        for action in (
            "switch -c feat/y", "switch other", "checkout other", "checkout -B feat/q",
            f"switch {self.long}create feat/q", "switch -C feat/q", "checkout -bfeat/q",
            f"switch {self.long}force-create feat/q", f"checkout {self.long}orphan feat/q",
            f"switch {self.long}orphan feat/q",
        ):
            with self.subTest(action=action):
                self.assert_silent(self.invoke(f"git {action} && git commit -m x"))

    def test_create_default_branch_with_attached_or_separate_name(self):
        self.git("branch", "-m", "feat/x", cwd=self.clone)
        for action in (
            "switch -cmain", "switch -C main", "switch -qcmain HEAD", f"switch {self.long}create=main",
            f"switch {self.long}force-create=main", f"switch {self.long}orphan=main",
            "checkout -b main", "checkout -Bmain HEAD", f"checkout {self.long}orphan=main",
        ):
            with self.subTest(action=action):
                self.assert_refused(self.invoke(f"git {action} && git commit -m x"))

    def test_checkout_path_keeps_branch_but_commit_detaches(self):
        self.assert_refused(self.invoke("git checkout tracked.txt && git commit -m x"))
        self.assert_silent(self.invoke("git switch -c feat/n; git checkout tracked.txt; git commit"))
        self.assert_silent(self.invoke("git checkout origin/main && git commit -m x"))
        self.git("tag", "tracked.txt", cwd=self.clone)
        self.assert_silent(self.invoke("git checkout tracked.txt && git commit -m x"))

    def test_create_existing_branch_keeps_effective_branch_unless_forced(self):
        self.git("branch", "other", cwd=self.clone)
        for action in ("switch -c other", "checkout -b other", "switch -qcother", "checkout -bother",
                       f"switch {self.long}create other", f"switch {self.long}create=other"):
            with self.subTest(action=action):
                self.assert_refused(self.invoke(f"git {action}; git commit -m x", "PowerShell"))
        for action in ("switch -C other", "checkout -B other", f"switch {self.long}force-create other"):
            with self.subTest(action=action):
                self.assert_silent(self.invoke(f"git {action} && git commit -m x"))
        self.assert_silent(self.invoke("git switch other; git switch -c main; git commit", "PowerShell"))

    def test_unknown_branch_after_rename_detach_or_ambiguous_checkout(self):
        for action in (
            "branch -m x", "branch -M x", f"branch {self.long}move x", "switch -", "checkout -",
            f"switch {self.long}detach", "switch -d main", f"checkout {self.long}detach main",
            "checkout -d main", "checkout missing.txt", "checkout HEAD", "switch other main",
            "checkout main tracked.txt", f"switch {self.long} main",
        ):
            with self.subTest(action=action):
                self.assert_silent(self.invoke(f"git {action} && git commit -m x"))

    def test_last_switch_in_same_worktree_controls_each_commit(self):
        self.assert_refused(self.invoke("git switch -c feat/z && git switch main && git commit -m x"))
        self.assert_refused(self.invoke("git switch -; git checkout main; git commit"))
        self.assert_refused(self.invoke("git -C ../source switch x; git commit"))
        (self.clone / "sub").mkdir()
        self.assert_silent(self.invoke("git -C sub switch x; git commit"))
        self.assert_silent(self.invoke("git switch -c feat/y; git -C ../source switch main; git commit"))
        self.assert_refused(self.invoke("git switch -c feat/y; git -C sub switch main; git commit"))
        self.assert_silent(self.invoke("git switch -c feat/y; git fetch; git commit"))
        self.assert_refused(self.invoke("git commit -m first; git switch -c feat/y; git commit -m second"))
        last = json.loads(self.refused.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(last["calls"], ["commit -m first"])

    def test_tag_named_like_default_branch(self):
        self.git("tag", "main", cwd=self.clone)
        self.assert_refused(self.invoke("git commit -m x"))

    def test_unexpected_symbolic_ref_prefixes(self):
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/heads/main", cwd=self.clone)
        self.assert_silent(self.invoke("git commit"))
        self.git("remote", "set-head", "origin", "-a", cwd=self.clone)
        self.git("symbolic-ref", "HEAD", "refs/remotes/origin/main", cwd=self.clone)
        self.assert_silent(self.invoke("git commit"))

    def test_mentions_other_subcommands_and_nested_shells(self):
        for command in (
            'echo "git commit"', "echo git commit", "git status # git commit", "cat <<'EOF'\ngit commit\nEOF",
            f"git log {self.long}grep commit", "git show commit", "git commit-tree", "git commit-graph",
            "git push origin main # commit", "ssh host 'git commit'", "wsl git commit", "bash -c 'git commit'",
            'echo "$(git commit)"',
        ):
            with self.subTest(command=command):
                self.assert_silent(self.invoke(command))
        self.assertFalse(self.refused.exists())

    def test_marker_in_data_is_not_an_override(self):
        for command in (
            'git commit -m "git commit # commit-on-default-ok: message"',
            "echo '# commit-on-default-ok: quoted'; git commit",
            "git commit -F - <<'EOF'\n# commit-on-default-ok: body\nEOF",
        ):
            with self.subTest(command=command):
                self.assert_refused(self.invoke(command))
        self.assertFalse(self.overrides.exists())
        first = json.loads(self.refused.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(first["calls"], ['commit -m "git commit # commit-on-default-ok: message"'])

    def test_override_comment_logs_calls(self):
        self.assert_silent(self.invoke("git commit; git commit -m y # commit-on-default-ok: fixture"))
        row = read_json_test(self.overrides)
        self.assertEqual((row["cwd"], row["reason"]), (str(self.clone), "fixture"))
        self.assertEqual(row["calls"], ["commit", "commit -m y"])
        self.assertFalse(self.refused.exists())

    def test_unwritable_logs_preserve_verdict(self):
        self.refused.mkdir()
        self.overrides.mkdir()
        self.assert_refused(self.invoke("git commit"))
        self.assert_silent(self.invoke("git commit # commit-on-default-ok: fixture"))

    def test_one_line_per_repository(self):
        other = self.home / "other"
        self.git("clone", "-q", str(self.origin), str(other))
        result = self.invoke("git commit; git -C . commit; git -C ../other commit")
        self.assert_refused(result)
        self.assertEqual(result.stderr.count("\n- "), 2)
        self.assertIn(f"- {other.as_posix()}: on main, the default branch of origin\n", result.stderr)
        self.assertEqual(read_json_test(self.refused)["calls"], ["commit", "-C . commit", "-C ../other commit"])


class SecretGuardTests(HookCase):
    def invoke(self, tool_name, tool_input):
        return self.run_hook(
            "secret_guard.py", {"tool_name": tool_name, "tool_input": tool_input}
        )

    def test_aws_literal_is_blocked(self):
        credential = "AK" + "IA" + "0123456789ABCDEF"
        result = self.invoke("Write", {"file_path": "safe.txt", "content": credential})
        self.assertEqual(result.returncode, 2)
        self.assertIn("AWS", result.stderr)

    def test_environment_filename_rules(self):
        blocked = self.invoke("Write", {"file_path": "C:/work/.env", "content": "benign"})
        allowed = self.invoke(
            "Write", {"file_path": "C:/work/.env.example", "content": "benign"}
        )
        self.assertEqual(blocked.returncode, 2)
        self.assertEqual(allowed.returncode, 0)

    def test_placeholder_assignment_is_allowed(self):
        result = self.invoke(
            "Write", {"file_path": "config.txt", "content": 'password = "changeme"'}
        )
        self.assertEqual(result.returncode, 0)

    def test_literal_assignment_is_blocked(self):
        value = "Q7m" + "v9Kp" + "2L4xZ"
        result = self.invoke(
            "Write", {"file_path": "config.txt", "content": f'password = "{value}"'}
        )
        self.assertEqual(result.returncode, 2)

    def test_edit_jwt_is_blocked(self):
        token = "ey" + "Jabcdefghijk.abcdefghijk.abcdefghijk"
        result = self.invoke(
            "Edit", {"file_path": "main.txt", "new_string": token}
        )
        self.assertEqual(result.returncode, 2)

    def test_multiedit_slack_token_is_blocked(self):
        token = "xox" + "b-abcdefghijklmno"
        result = self.invoke(
            "MultiEdit",
            {
                "file_path": "main.txt",
                "edits": [{"new_string": "safe"}, {"new_string": token}],
            },
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("Slack", result.stderr)

    def test_bash_github_token_is_blocked(self):
        token = "gh" + "p_" + "abcdefghijklmnopqrstuv"
        result = self.invoke("Bash", {"command": f"export TOKEN={token}"})
        self.assertEqual(result.returncode, 2)

    def test_bash_variable_reference_is_allowed(self):
        result = self.invoke("Bash", {"command": 'export TOKEN="$TOKEN"'})
        self.assertEqual(result.returncode, 0)

    def test_powershell_dsn_is_blocked(self):
        dsn = "post" + "gresql://user:password123@db.example.invalid/db"
        result = self.invoke("PowerShell", {"command": f"$env:DATABASE_URL='{dsn}'"})
        self.assertEqual(result.returncode, 2)

    def test_hook_content_is_exempt(self):
        credential = "AK" + "IA" + "0123456789ABCDEF"
        path = self.home / ".claude" / "hooks" / "anything.py"
        result = self.invoke("Write", {"file_path": str(path), "content": credential})
        self.assertEqual(result.returncode, 0)

    def test_benign_write_is_allowed(self):
        result = self.invoke(
            "Write", {"file_path": "notes.txt", "content": "ordinary content"}
        )
        self.assertEqual(result.returncode, 0)


class SessionContextTests(HookCase):
    def create_repo(self, expected="a@b.c"):
        repo = Path(tempfile.mkdtemp(dir=self.home))
        subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
        subprocess.run(
            ["git", "config", "user.name", "Hook Test"], cwd=repo, check=True
        )
        subprocess.run(
            ["git", "config", "user.email", "a@b.c"], cwd=repo, check=True
        )
        (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
        subprocess.run(["git", "add", "tracked.txt"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, capture_output=True, check=True)
        local = self.home / ".claude" / "local"
        local.mkdir(parents=True, exist_ok=True)
        machine = {"identities": {str(repo): expected}, "health": None}
        (local / "machine.json").write_text(json.dumps(machine), encoding="utf-8")
        return repo

    def context(self, cwd):
        result = self.run_hook(
            "session_context.py", {"cwd": str(cwd)}
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        value = json.loads(result.stdout)
        return value["hookSpecificOutput"]["additionalContext"]

    def context_with_disk_usage(self, disk_usage, *, temp=None):
        import session_context

        payload = {"cwd": str(self.home)}
        temp = self.home.parent if temp is None else temp
        with (
            mock.patch.object(session_context, "read_payload", return_value=payload),
            mock.patch.object(session_context, "hooks_home", return_value=self.home),
            mock.patch.object(session_context, "git_run", return_value="false"),
            mock.patch.object(session_context, "process_context", return_value="none"),
            mock.patch.object(session_context.tempfile, "gettempdir", return_value=str(temp)),
            mock.patch.object(session_context.shutil, "disk_usage", disk_usage),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(session_context.main(), 0)
        context = json.loads(output.getvalue())["hookSpecificOutput"]["additionalContext"]
        self.assertIn(f"cwd: {self.home}", context.splitlines())
        return context

    def test_low_disk_warns_once_for_shared_volume(self):
        gb = 1024**3
        usage = mock.Mock(return_value=mock.Mock(free=9 * gb + 3 * gb // 8, total=120 * gb + gb // 2))
        context = self.context_with_disk_usage(usage)
        volume = self.home.drive.upper() or next(path for path in self.home.parents if path.is_mount())
        warnings = [line for line in context.splitlines() if line.startswith("Low disk:")]
        self.assertEqual(warnings, [
            f"Low disk: 9.4 GB free of 120.5 GB on {volume} (home and Temp); test suites and builds fail when it fills. "
            f"Clear old folders in {self.home.parent} or run temp_sweep.py."
        ])
        usage.assert_called_once_with(self.home)

    def test_low_disk_skips_warning_at_or_above_threshold(self):
        threshold = 10 * 1024**3
        for free in (threshold, threshold + 1):
            with self.subTest(free=free):
                usage = mock.Mock(return_value=mock.Mock(free=free, total=20 * threshold))
                self.assertNotIn("Low disk:", self.context_with_disk_usage(usage))
                usage.assert_called_once_with(self.home)

    def test_low_disk_uses_percent_threshold_for_small_volume(self):
        gb = 1024**3
        total = 39 * gb // 10
        for free, warns in ((38 * gb // 10, False), (2 * gb // 10, True)):
            with self.subTest(free=free):
                usage = mock.Mock(return_value=mock.Mock(free=free, total=total))
                context = self.context_with_disk_usage(usage)
                if warns:
                    self.assertIn("Low disk: 0.2 GB free of 3.9 GB", context)
                else:
                    self.assertNotIn("Low disk:", context)

    def test_low_disk_home_warning_suggests_freeing_space_on_home_volume(self):
        home_drive = self.home.drive.upper()
        volume = home_drive or next(path for path in self.home.parents if path.is_mount())
        temp_drive = ("Y:" if home_drive == "Z:" else "Z:") if home_drive else ""
        temp = Path(f"{temp_drive}/test-temp")
        temp_device = self.home.stat().st_dev + 1
        original_stat = Path.stat

        def stat(path, *args, **kwargs):
            if path == temp:
                return mock.Mock(st_dev=temp_device)
            return original_stat(path, *args, **kwargs)

        gb = 1024**3
        usage = mock.Mock(side_effect=[mock.Mock(free=2 * gb, total=100 * gb), mock.Mock(free=30 * gb, total=100 * gb)])
        with mock.patch.object(Path, "stat", stat):
            context = self.context_with_disk_usage(usage, temp=temp)
        warnings = [line for line in context.splitlines() if line.startswith("Low disk:")]
        self.assertEqual(warnings, [
            f"Low disk: 2.0 GB free of 100.0 GB on {volume} (home); test suites and builds fail when it fills. "
            f"Free space on {volume}."
        ])
        self.assertEqual(usage.call_args_list, [mock.call(self.home), mock.call(temp)])

    def test_low_disk_skips_warning_on_disk_usage_error(self):
        usage = mock.Mock(side_effect=OSError("usage unavailable"))
        self.assertNotIn("Low disk:", self.context_with_disk_usage(usage))
        usage.assert_called_once_with(self.home)

    def test_matching_identity(self):
        repo = self.create_repo()
        context = self.context(repo)
        self.assertIn("branch:", context)
        self.assertIn("reflog:", context)
        self.assertIn("identity: a@b.c", context)
        self.assertIn("expected: a@b.c", context)
        self.assertNotIn("MISMATCH", context)

    def test_identity_mismatch(self):
        repo = self.create_repo("x@y.z")
        self.assertIn("MISMATCH", self.context(repo))

    def test_newest_handoff(self):
        repo = self.create_repo()
        older = repo / "HANDOFF-2026-01-01-x.md"
        newer = repo / "HANDOFF-2026-02-01-y.md"
        older.write_text("old", encoding="utf-8")
        newer.write_text("new", encoding="utf-8")
        now = time.time()
        os.utime(older, (now - 10, now - 10))
        os.utime(newer, (now, now))
        self.assertIn(newer.name, self.context(repo))

    def test_health_log(self):
        repo = self.create_repo()
        log = repo / "daily.log"
        log.write_text("ERROR first\nok\nerror second\n", encoding="utf-8")
        machine = {
            "identities": {str(repo): "a@b.c"},
            "health": {
                "type": "newest_log",
                "glob": str(repo / "*.log"),
                "error_regex": "error",
                "done_marker": "complete marker",
                "label": "Daily Test",
            },
        }
        path = self.home / ".claude" / "local" / "machine.json"
        path.write_text(json.dumps(machine), encoding="utf-8")
        context = self.context(repo)
        self.assertIn("2 error lines", context)
        self.assertIn("no completion marker", context)

    def test_non_git_directory(self):
        directory = Path(tempfile.mkdtemp(dir=self.home))
        context = self.context(directory)
        self.assertIn("branch: not a git repo", context)

    def test_compact_prepends_handoff_reminder(self):
        directory = Path(tempfile.mkdtemp(dir=self.home))
        for handoff in (None, directory / "HANDOFF-test.md"):
            if handoff is not None:
                handoff.write_text("Test state.\n", encoding="utf-8")
            for source in ("compact", "startup"):
                with self.subTest(handoff=handoff, source=source):
                    result = self.run_hook("session_context.py", {
                        "cwd": str(directory), "source": source,
                    })
                    self.assertEqual(result.returncode, 0, result.stderr)
                    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
                    if source == "compact":
                        reminder = (
                            f"compacted: the context was just compacted; read {handoff} before continuing, it is the newest handoff in this folder"
                            if handoff else
                            "compacted: the context was just compacted and no handoff exists in this folder; the pre-compaction detail is gone, rely on the summary"
                        )
                        self.assertEqual(context.splitlines()[0], reminder)
                    else:
                        self.assertNotIn("compacted:", context)
                        self.assertTrue(context.startswith("cwd: "))
                    self.assertIn(f"handoff: {handoff or 'none'}", context)

    def test_compaction_clears_stamp_and_startup_keeps_it(self):
        directory = Path(tempfile.mkdtemp(dir=self.home))
        stamp = nudge_stamp(self.home, "compact-test")
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text("old stamp\n", encoding="utf-8")
        for source in ("startup", "compact"):
            result = self.run_hook("session_context.py", {
                "cwd": str(directory), "source": source, "session_id": " compact-test ",
            })
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(stamp.exists(), source != "compact")

    def test_compaction_unlinks_write_error_marker(self):
        import session_context

        stamp = nudge_stamp(self.home, "compact-marker")
        marker = stamp.with_name(stamp.name + ".write-error")
        for stamp_present in (True, False):
            with self.subTest(stamp_present=stamp_present):
                if stamp_present:
                    atomic_write_text(stamp, "old stamp\n")
                atomic_write_text(marker, "28")
                with mock.patch.object(session_context, "hooks_home", return_value=self.home), mock.patch.object(session_context, "git_run", return_value="false"), mock.patch.object(session_context, "process_context", return_value="none"):
                    session_context.build_context({"cwd": str(self.home), "source": "compact", "session_id": "compact-marker"})
                self.assertFalse(stamp.exists())
                self.assertFalse(marker.exists())

    def test_startup_keeps_write_error_marker(self):
        import session_context

        stamp = nudge_stamp(self.home, "startup-marker")
        atomic_write_text(stamp, "old stamp\n")
        marker = stamp.with_name(stamp.name + ".write-error")
        atomic_write_text(marker, "28")
        with mock.patch.object(session_context, "hooks_home", return_value=self.home), mock.patch.object(session_context, "git_run", return_value="false"), mock.patch.object(session_context, "process_context", return_value="none"):
            session_context.build_context({"cwd": str(self.home), "source": "startup", "session_id": "startup-marker"})
        self.assertTrue(stamp.exists())
        self.assertTrue(marker.exists())

    def test_compaction_reports_failed_handoff_lookup(self):
        import session_context
        with mock.patch.object(Path, "glob", side_effect=OSError("lookup failed")), \
                mock.patch.object(session_context, "git_run", return_value="false"), \
                mock.patch.object(session_context, "process_context", return_value="none"), \
                mock.patch.dict(os.environ, {"CLAUDE_HOOKS_HOME": str(self.home)}):
            context = session_context.build_context({"cwd": str(self.home), "source": "compact"})
        self.assertEqual(context.splitlines()[0], "compacted: the context was just compacted; the handoff lookup failed, check the working folder for HANDOFF files before continuing")
        self.assertIn("handoff: unavailable (lookup failed)", context)

    def test_compaction_unlinks_stamp_while_locked(self):
        import session_context

        stamp = nudge_stamp(self.home, "compact-lock-test")
        atomic_write_text(stamp, "old stamp\n")
        original_unlink = Path.unlink
        attempts = []

        def unlink(path, *args, **kwargs):
            if path == stamp:
                with self.assertRaises(TimeoutError):
                    with file_lock(stamp, timeout=0):
                        self.fail("stamp removed without its lock")
                attempts.append(path)
            return original_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", autospec=True, side_effect=unlink), mock.patch.object(session_context, "git_run", return_value="false"), mock.patch.object(session_context, "process_context", return_value="none"), mock.patch.object(session_context, "hooks_home", return_value=self.home):
            session_context.build_context({"cwd": str(self.home), "source": "compact", "session_id": "compact-lock-test"})
        self.assertEqual(attempts, [stamp])
        self.assertFalse(stamp.exists())

    def test_compaction_without_stamp_leaves_no_files(self):
        import session_context

        home = Path(tempfile.mkdtemp(dir=self.home))
        with mock.patch.object(session_context, "hooks_home", return_value=home), mock.patch.object(session_context, "git_run", return_value="false"), mock.patch.object(session_context, "process_context", return_value="none"):
            session_context.build_context({"cwd": str(home), "source": "compact", "session_id": "probe-session"})
        self.assertEqual(list(nudge_stamp(home, "probe-session").parent.iterdir()), [])

    def test_compaction_resets_stamp_when_lock_fails(self):
        import session_context

        stamp = nudge_stamp(self.home, "compact-lock-failure")
        for error in (OSError(37, "No locks available"), TimeoutError("busy")):
            atomic_write_text(stamp, "200000 timestamp saved\n")
            with self.subTest(error=error), mock.patch.object(session_context, "file_lock", side_effect=error), mock.patch.object(session_context, "hooks_home", return_value=self.home), mock.patch.object(session_context, "git_run", return_value="false"), mock.patch.object(session_context, "process_context", return_value="none"):
                session_context.build_context({"cwd": str(self.home), "source": "compact", "session_id": "compact-lock-failure"})
            self.assertFalse(stamp.exists())


class SessionContextUpdateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix=TEST_TEMP_PREFIX)
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.home = self.base / "home"
        local = self.home / ".claude" / "local"
        local.mkdir(parents=True)
        self.record = local / "installed.json"
        self.state = local / "update-check.json"
        self.source = self.base / "source"
        self.clone = self.base / "installed clone"
        self.today = datetime.date.today().isoformat()
        self.fetch = mock.Mock()
        self.enterContext(update_git_environment(self.home))
        self.enterContext(mock.patch.dict(os.environ, {"HARNESS_UPDATE_CHECK_SECONDS": "60"}))

    def git(self, cwd, *arguments):
        result = subprocess.run(
            ["git", "-C", str(cwd), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *arguments],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def create_clone(self, *, behind=False):
        origin = self.base / "origin.git"
        self.git(self.base, "init", "--bare", "-q", "-b", "main", str(origin))
        self.git(self.base, "init", "-q", "-b", "main", str(self.source))
        (self.source / "tracked.txt").write_text("initial\n", encoding="utf-8")
        self.git(self.source, "add", "tracked.txt")
        self.git(self.source, "commit", "-qm", "initial")
        self.git(self.source, "remote", "add", "origin", str(origin))
        self.git(self.source, "push", "-q", "origin", "main")
        self.git(self.base, "clone", "-q", str(origin), str(self.clone))
        self.installed = self.git(self.clone, "rev-parse", "HEAD")
        self.record.write_text(json.dumps({"folder": str(self.clone), "commit": self.installed}), encoding="utf-8")
        if behind:
            self.git(self.source, "commit", "--allow-empty", "-qm", "upstream change")
            self.git(self.source, "push", "-q", "origin", "main")
            self.git(self.clone, "fetch", "--quiet", "origin")
            self.latest = self.git(self.clone, "rev-parse", "origin/main")

    def run_update(self, source="startup"):
        import session_context

        with mock.patch.object(session_context, "read_payload", return_value={"source": source}), \
                mock.patch.object(session_context, "build_context", return_value="existing context"), \
                mock.patch.object(session_context, "start_update_fetch", self.fetch), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(session_context.main(), 0)
        return json.loads(output.getvalue())

    def assert_no_update(self, output):
        self.assertNotIn("systemMessage", output)
        self.assertEqual(output["hookSpecificOutput"]["additionalContext"], "existing context")

    def assert_update(self, output, notice, instruction):
        self.assertEqual(output["systemMessage"], notice)
        self.assertEqual(output["hookSpecificOutput"]["additionalContext"], f"existing context\nupdate: {notice} {instruction}")
        self.assertEqual(read_json_test(self.state), {"fetched": self.today, "checked": self.today, "notified": self.today})

    def test_update_fast_forward_and_fetch_only_once(self):
        self.create_clone(behind=True)
        self.git(self.clone, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        notice = (f"Harness update available: 1 commit behind origin/main "
                  f'(installed {self.installed[:7]}, latest {self.latest[:7]}). Say "update harness" to install it.')
        instruction = (f'If the user agrees, run: git -C "{self.clone}" pull --ff-only, then python "{self.clone}/install.py". '
                       "Ask first; never update without the user's yes.")
        self.assert_update(self.run_update("clear"), notice, instruction)
        self.assert_no_update(self.run_update())
        self.fetch.assert_called_once_with(self.clone)

    def test_update_up_to_date_checks_only_once_per_day(self):
        self.create_clone()
        self.assert_no_update(self.run_update())
        self.assertEqual(read_json_test(self.state), {"fetched": self.today, "checked": self.today})
        with mock.patch("session_context.git_run") as git_run, \
                mock.patch("session_context.atomic_write_text") as write:
            self.assert_no_update(self.run_update())
        git_run.assert_not_called()
        write.assert_not_called()
        self.fetch.assert_called_once_with(self.clone)

    def test_update_timeout_is_silent_and_retries(self):
        self.create_clone(behind=True)
        with mock.patch.dict(os.environ, {"HARNESS_UPDATE_CHECK_SECONDS": "0.001"}), \
                mock.patch("session_context.time") as update_time, \
                mock.patch("session_context.git_run") as git_run:
            update_time.monotonic.side_effect = [0, 0.01]
            self.assert_no_update(self.run_update())
        git_run.assert_not_called()
        self.assertEqual(read_json_test(self.state), {"fetched": self.today})
        self.assertIn("systemMessage", self.run_update())
        self.assertEqual(read_json_test(self.state), {"fetched": self.today, "checked": self.today, "notified": self.today})
        self.fetch.assert_called_once_with(self.clone)

    def test_update_uncommitted_changes(self):
        self.create_clone(behind=True)
        (self.clone / "tracked.txt").write_text("edited\n", encoding="utf-8")
        notice = f"Harness is 1 commit behind origin/main, but {self.clone} cannot fast-forward (uncommitted changes); update it by hand."
        self.assert_update(self.run_update(), notice, "Explain the reason; do not run git commands to force it.")

    def test_update_untracked_file_allows_fast_forward(self):
        self.create_clone(behind=True)
        (self.clone / "untracked.txt").write_text("untracked\n", encoding="utf-8")
        output = self.run_update()
        self.assertTrue(output["systemMessage"].startswith("Harness update available: 1 commit behind origin/main "))

    def test_update_wrong_branch(self):
        self.create_clone(behind=True)
        self.git(self.clone, "checkout", "-qb", "other")
        notice = f"Harness is 1 commit behind origin/main, but {self.clone} cannot fast-forward (on branch other); update it by hand."
        self.assert_update(self.run_update(), notice, "Explain the reason; do not run git commands to force it.")

    def test_update_feature_commits_with_upstream_at_installed_commit_are_silent(self):
        self.create_clone()
        self.git(self.clone, "checkout", "-qb", "feature")
        self.git(self.clone, "commit", "--allow-empty", "-qm", "first feature change")
        self.git(self.clone, "commit", "--allow-empty", "-qm", "second feature change")
        self.assert_no_update(self.run_update())
        self.assertEqual(read_json_test(self.state), {"fetched": self.today, "checked": self.today})

    def test_update_feature_at_new_upstream_tip_requires_manual_update(self):
        self.create_clone(behind=True)
        self.git(self.clone, "checkout", "-qb", "feature", "origin/main")
        notice = f"Harness is 1 commit behind origin/main, but {self.clone} cannot fast-forward (on branch feature); update it by hand."
        self.assert_update(self.run_update(), notice, "Explain the reason; do not run git commands to force it.")

    def test_update_diverged(self):
        self.create_clone(behind=True)
        self.git(self.clone, "commit", "--allow-empty", "-qm", "local change")
        notice = f"Harness is 1 commit behind origin/main, but {self.clone} cannot fast-forward (diverged from origin/main); update it by hand."
        self.assert_update(self.run_update(), notice, "Explain the reason; do not run git commands to force it.")

    def test_update_pending_install(self):
        self.create_clone(behind=True)
        self.git(self.clone, "merge", "--ff-only", "origin/main")
        notice = (f"Harness clone at {self.clone} has 1 commit that was never installed "
                  f'(installed {self.installed[:7]}, clone {self.latest[:7]}). Say "update harness" to install them.')
        instruction = f'If the user agrees, run: python "{self.clone}/install.py". Ask first; never update without the user\'s yes.'
        self.assert_update(self.run_update(), notice, instruction)

    def test_update_dirty_clone_at_upstream_tip_is_silent(self):
        self.create_clone(behind=True)
        self.git(self.clone, "merge", "--ff-only", "origin/main")
        (self.clone / "tracked.txt").write_text("edited\n", encoding="utf-8")
        self.assert_no_update(self.run_update())
        self.assertEqual(read_json_test(self.state), {"fetched": self.today, "checked": self.today})

    def test_update_dirty_clone_with_pending_commits_and_upstream_ahead(self):
        self.create_clone(behind=True)
        self.git(self.clone, "merge", "--ff-only", "origin/main")
        self.git(self.source, "commit", "--allow-empty", "-qm", "another upstream change")
        self.git(self.source, "push", "-q", "origin", "main")
        self.git(self.clone, "fetch", "--quiet", "origin")
        (self.clone / "tracked.txt").write_text("edited\n", encoding="utf-8")
        notice = f"Harness is 2 commits behind origin/main, but {self.clone} cannot fast-forward (uncommitted changes); update it by hand."
        self.assert_update(self.run_update(), notice, "Explain the reason; do not run git commands to force it.")

    def test_update_counts_only_descendants_of_installed_commit(self):
        self.create_clone(behind=True)
        self.git(self.clone, "checkout", "-qb", "local")
        self.git(self.clone, "commit", "--allow-empty", "-qm", "installed local change")
        installed = self.git(self.clone, "rev-parse", "HEAD")
        self.record.write_text(json.dumps({"folder": str(self.clone), "commit": installed}), encoding="utf-8")
        self.git(self.clone, "checkout", "-q", "main")
        self.assert_no_update(self.run_update())
        self.assertEqual(read_json_test(self.state), {"fetched": self.today, "checked": self.today})

        self.git(self.clone, "merge", "--ff-only", "local")
        self.git(self.clone, "commit", "--allow-empty", "-qm", "first pending change")
        self.git(self.clone, "commit", "--allow-empty", "-qm", "second pending change")
        yesterday = (datetime.date.fromisoformat(self.today) - datetime.timedelta(days=1)).isoformat()
        self.state.write_text(json.dumps({"fetched": self.today, "checked": yesterday}), encoding="utf-8")
        self.assert_no_update(self.run_update())
        self.assertEqual(read_json_test(self.state), {"fetched": self.today, "checked": self.today})

    def test_update_worktree_install_does_nothing(self):
        self.create_clone(behind=True)
        worktree = self.base / "worktree"
        self.git(self.clone, "worktree", "add", "--detach", str(worktree), self.installed)
        self.assertTrue((worktree / ".git").is_file())
        self.record.write_text(json.dumps({"folder": str(worktree), "commit": self.installed}), encoding="utf-8")
        self.assert_no_update(self.run_update())
        self.fetch.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_update_resume_does_nothing(self):
        self.create_clone(behind=True)
        self.assert_no_update(self.run_update("resume"))
        self.fetch.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_update_missing_install_record(self):
        self.assert_no_update(self.run_update())
        self.fetch.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_update_missing_commit_object(self):
        self.create_clone(behind=True)
        self.record.write_text(json.dumps({"folder": str(self.clone), "commit": "0" * 40}), encoding="utf-8")
        self.assert_no_update(self.run_update())
        self.assertEqual(read_json_test(self.state), {"fetched": self.today})

    def test_update_invalid_state_and_fetch_failure(self):
        self.create_clone(behind=True)
        self.state.write_text(json.dumps({"fetched": "invalid", "notified": self.today}), encoding="utf-8")
        self.fetch.side_effect = OSError("fixture launch failure")
        self.assertIn("systemMessage", self.run_update())
        self.assertEqual(read_json_test(self.state), {"fetched": self.today, "checked": self.today, "notified": self.today})
        self.assert_no_update(self.run_update())
        self.fetch.assert_called_once_with(self.clone)

    def test_update_fetch_starts_in_background(self):
        from session_context import start_update_fetch

        with mock.patch("session_context.subprocess.Popen") as popen:
            start_update_fetch(self.clone)
        popen.assert_called_once()
        args, kwargs = popen.call_args
        self.assertEqual(args, (["git", "-C", str(self.clone), "fetch", "--quiet", "origin"],))
        for stream in ("stdin", "stdout", "stderr"):
            self.assertEqual(kwargs[stream], subprocess.DEVNULL)
        self.assertEqual(kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")
        if os.name == "nt":
            self.assertEqual(kwargs["creationflags"], subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
        else:
            self.assertIs(kwargs["start_new_session"], True)
        self.assertEqual(popen.return_value.mock_calls, [])

    def test_update_emit_context_without_message_keeps_old_json(self):
        from _common import emit_context

        with contextlib.redirect_stdout(io.StringIO()) as output:
            emit_context("SessionStart", "caf\u00e9\nexample")
        self.assertEqual(output.getvalue(), '{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "caf\u00e9\\nexample"}}\n')


class PrBriefNudgeTests(HookCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(dir=type(self).home))
        self.skill = self.home / ".claude" / "skills" / "pr-brief" / "SKILL.md"
        self.skill.parent.mkdir(parents=True)
        self.skill.write_text("fixture", encoding="utf-8")
        self.url = "https://github.com/acme/widgets/pull/7"
        self.payload = {
            "hook_event_name": "PostToolUse", "tool_name": "Bash",
            "tool_input": {"command": "gh pr create"}, "tool_response": self.url,
        }

    def assert_nudge(self, url=None, filename="widgets-pr7.pdf"):
        result = self.run_hook("pr_brief_nudge.py", self.payload)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads(result.stdout), {"hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": f"A pull request was opened: {url or self.url}. Run the pr-brief skill for it now and write {filename} to ~/.claude/plans/pr-briefs/, print the PDF path, then continue the task from where it was without asking. The user did not type this; it comes from the pr_brief_nudge hook.",
        }})

    def assert_silent(self, result=None):
        if result is None:
            result = self.run_hook("pr_brief_nudge.py", self.payload)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")

    def test_gh_create_string_response_emits_exact_text(self):
        self.assert_nudge()
        self.assertFalse((self.home / ".claude" / "plans").exists())

    def test_ghx_create_emits(self):
        for path in ("tools/ghx.py", "F:/x/tools/ghx.py"):
            with self.subTest(path=path):
                self.payload["tool_input"]["command"] = "python " + path + " pr create"
                self.assert_nudge()

    def test_double_quoted_path_with_space_emits(self):
        for name in ("gh", "gh.exe", "ghx.py"):
            with self.subTest(name=name):
                self.payload["tool_input"]["command"] = 'python "F:\\My Tools\\harness\\tools\\' + name + '" pr create'
                self.assert_nudge()

    def test_single_quoted_path_with_space_emits(self):
        for name in ("gh", "gh.exe", "ghx.py"):
            with self.subTest(name=name):
                self.payload["tool_input"]["command"] = "python 'F:\\My Tools\\harness\\tools\\" + name + "' pr create"
                self.assert_nudge()

    def test_command_substitution_create_emits(self):
        self.payload["tool_input"]["command"] = "URL=$(gh pr create " + "-" * 2 + "fill)"
        self.assert_nudge()

    def test_powershell_subexpression_create_emits(self):
        self.payload["tool_name"] = "PowerShell"
        self.payload["tool_input"]["command"] = "$u = (gh pr create " + "-" * 2 + "fill)"
        self.assert_nudge()

    def test_backtick_create_emits(self):
        self.payload["tool_input"]["command"] = "URL=`gh pr create " + "-" * 2 + "fill`"
        self.assert_nudge()

    def test_echo_unrelated_substitution_with_url_is_silent(self):
        self.payload["tool_input"]["command"] = 'echo "$(date) pr create"'
        self.assert_silent()

    def test_ghx_options_before_create_emit(self):
        self.payload["tool_input"]["command"] = "python tools/ghx.py " + "-" * 2 + "user fixture-login " + "-" * 2 + "cwd /work/alpha pr create"
        self.assert_nudge()

    def test_gh_repo_option_before_create_emits(self):
        for option in ("-R acme/widgets", "-" * 2 + "repo acme/widgets"):
            with self.subTest(option=option):
                self.payload["tool_input"]["command"] = "gh " + option + " pr create"
                self.assert_nudge()

    def test_gh_exe_create_emits(self):
        self.payload["tool_input"]["command"] = "gh.exe pr create"
        self.assert_nudge()

    def test_echo_ghx_without_url_is_silent(self):
        self.payload["tool_input"]["command"] = 'echo "ghx.py pr create"'
        self.payload["tool_response"] = "ghx.py pr create"
        self.assert_silent()

    def test_pr_create_without_gh_is_silent(self):
        for command in ("pr create", "gh pr view; pr create", "python tools/ghx.py; pr create"):
            with self.subTest(command=command):
                self.payload["tool_input"]["command"] = command
                self.assert_silent()

    def test_gitlab_post_web_url_emits(self):
        url = "https://gitlab.example.com/group/sub/widgets/-/merge_requests/12"
        self.payload["tool_input"]["command"] = "curl -X POST https://gitlab.example.com/api/v4/projects/1/merge_requests"
        self.payload["tool_response"] = {"output": json.dumps({"web_url": url})}
        self.assert_nudge(url, "widgets-pr12.pdf")

    def test_gitlab_collection_encoded_project_post_emits(self):
        url = "https://gitlab.example.com/group/widgets/-/merge_requests/12"
        self.payload["tool_input"]["command"] = "curl -X POST https://gitlab.example.com/api/v4/projects/group%2Fwidgets/merge_requests"
        self.payload["tool_response"] = {"output": json.dumps({"web_url": url})}
        self.assert_nudge(url, "widgets-pr12.pdf")

    def test_gitlab_collection_post_with_query_emits(self):
        url = "https://gitlab.example.com/group/widgets/-/merge_requests/12"
        self.payload["tool_input"]["command"] = 'curl -X POST "https://gitlab.example.com/api/v4/projects/group%2Fwidgets/merge_requests?title=fixture"'
        self.payload["tool_response"] = {"output": json.dumps({"web_url": url})}
        self.assert_nudge(url, "widgets-pr12.pdf")

    def test_gitlab_existing_request_posts_are_silent(self):
        url = "https://gitlab.example.com/group/widgets/-/merge_requests/12"
        self.payload["tool_response"] = {"output": json.dumps({"web_url": url})}
        for tool in ("curl -X POST", "Invoke-RestMethod -Method Post", "Invoke-WebRequest -Method Post"):
            for action in ("approve", "notes", "merge"):
                with self.subTest(tool=tool, action=action):
                    self.payload["tool_name"] = "Bash" if tool.startswith("curl") else "PowerShell"
                    self.payload["tool_input"]["command"] = f"{tool} https://gitlab.example.com/api/v4/projects/group%2Fwidgets/merge_requests/12/{action}"
                    self.assert_silent()

    def test_powershell_collection_encoded_project_post_emits(self):
        url = "https://gitlab.example.com/group/widgets/-/merge_requests/12"
        self.payload["tool_name"] = "PowerShell"
        self.payload["tool_input"]["command"] = "Invoke-RestMethod -Method Post 'https://gitlab.example.com/api/v4/projects/group%2Fwidgets/merge_requests'"
        self.payload["tool_response"] = {"content": json.dumps({"web_url": url})}
        self.assert_nudge(url, "widgets-pr12.pdf")

    def test_glab_create_emits(self):
        url = "https://gitlab.example.com/group/sub/widgets/-/merge_requests/7"
        self.payload["tool_input"]["command"] = "glab mr create"
        self.payload["tool_response"] = {"stdout": url}
        self.assert_nudge(url)

    def test_push_option_url_in_stderr_emits(self):
        url = "https://gitlab.example.com/group/sub/widgets/-/merge_requests/7"
        for option in ("-o merge_request.create", "-omerge_request.create", "-" * 2 + "push-option=merge_request.create", "-" * 2 + "push-option 'merge_request.create'"):
            with self.subTest(option=option):
                self.payload["tool_input"]["command"] = "git push origin HEAD " + option
                self.payload["tool_response"] = {"stdout": "", "stderr": "remote: " + url}
                self.assert_nudge(url)

    def test_powershell_post_emits(self):
        self.payload["tool_name"] = "PowerShell"
        for tool in ("Invoke-RestMethod", "Invoke-WebRequest"):
            with self.subTest(tool=tool):
                self.payload["tool_input"]["command"] = tool + " -Method Post https://gitlab.example.com/api/v4/projects/1/merge_requests"
                self.assert_nudge()

    def test_post_option_forms_emit(self):
        for option in ("-X POST", "-" * 2 + "request POST", "-" * 2 + "data '{}'", "-d '{}'", "-" * 2 + "form title=fixture", "-F title=fixture"):
            with self.subTest(option=option):
                self.payload["tool_input"]["command"] = "curl " + option + " https://gitlab.example.com/api/v4/projects/1/merge_requests"
                self.assert_nudge()

    def test_dict_response_string_fields_emit(self):
        for key in ("stdout", "stderr", "output", "content"):
            with self.subTest(key=key):
                self.payload["tool_response"] = {"stdout": None, "stderr": 1, "output": [], "content": {}, key: self.url}
                self.assert_nudge()

    def test_first_url_determines_brief_name(self):
        url = "https://gitlab.example.com/group/sub/gadgets/-/merge_requests/12"
        self.payload["tool_response"] = {"stdout": url, "stderr": self.url}
        self.assert_nudge(url, "gadgets-pr12.pdf")

    def test_no_url_is_silent(self):
        self.payload["tool_response"] = "creation failed"
        self.assert_silent()

    def test_subagent_is_silent(self):
        self.payload["agent_id"] = "fixture-agent"
        self.assert_silent()

    def test_other_tool_is_silent(self):
        self.payload["tool_name"] = "Read"
        self.assert_silent()

    def test_missing_skill_is_silent(self):
        self.skill.unlink()
        self.assert_silent()

    def test_existing_pdf_is_silent(self):
        brief = self.home / ".claude" / "plans" / "pr-briefs" / "widgets-pr7.pdf"
        brief.parent.mkdir(parents=True)
        brief.write_bytes(b"fixture")
        self.assert_silent()

    def test_grep_without_url_is_silent(self):
        self.payload["tool_input"]["command"] = 'grep "gh pr create" fixture.txt'
        self.payload["tool_response"] = "gh pr create"
        self.assert_silent()

    def test_mentions_and_help_with_url_are_silent(self):
        for command in (
            'grep "gh pr create" fixture.txt', 'echo "glab mr create"',
            'cat "gh pr create"', 'sed "gh pr create" fixture.txt',
            'Select-String "gh pr create" fixture.txt', "gh pr create " + "-" * 2 + "help",
            "glab mr create " + "-" * 2 + "help",
            'grep "ghx.py pr create" fixture.txt', 'echo "ghx.py pr create"',
            'cat "ghx.py pr create"', 'sed "ghx.py pr create" fixture.txt',
            'Select-String "ghx.py pr create" fixture.txt', "python tools/ghx.py pr create " + "-" * 2 + "help",
        ):
            with self.subTest(command=command):
                self.payload["tool_input"]["command"] = command
                self.assert_silent()

    def test_non_creation_with_url_is_silent(self):
        for command in ("gh pr view", "git push origin HEAD", "git push origin merge_request.create", "curl https://gitlab.example.com/api/v4/projects/1/merge_requests"):
            with self.subTest(command=command):
                self.payload["tool_input"]["command"] = command
                self.assert_silent()

    def test_chained_creation_emits(self):
        self.payload["tool_input"]["command"] = 'echo "opening"; gh pr create'
        self.assert_nudge()

    def test_invalid_tool_input_is_silent(self):
        for value in (None, "gh pr create", {}, {"command": 7}):
            with self.subTest(value=value):
                self.payload["tool_input"] = value
                self.assert_silent()

    def test_invalid_response_is_silent(self):
        for value in (None, [], 7, {"web_url": self.url}, {"stdout": [self.url]}):
            with self.subTest(value=value):
                self.payload["tool_response"] = value
                self.assert_silent()

    def test_missing_and_malformed_payloads_are_silent(self):
        for raw in ("", "{", "null", "[]", "{}"):
            with self.subTest(raw=raw):
                self.assert_silent(self.run_hook("pr_brief_nudge.py", raw=raw))

    def test_unexpected_exception_has_one_line_diagnostic(self):
        import pr_brief_nudge
        with mock.patch.object(pr_brief_nudge, "read_payload", side_effect=OSError("fixture\nerror")), contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(pr_brief_nudge.main(), 0)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "pr-brief-nudge: fixture error\n")


class ContextSaveNudgeTests(HookCase):
    def setUp(self):
        import context_save_nudge
        self.nudge = context_save_nudge
        self.home = Path(tempfile.mkdtemp(dir=type(self).home))
        self.stamp = nudge_stamp(self.home, "test-session")
        self.directory = self.stamp.parent
        self.transcript = self.home / "transcript.jsonl"
        self.payload = {
            "session_id": "test-session", "cwd": str(self.home),
            "transcript_path": str(self.transcript),
            "hook_event_name": "PostToolUse", "tool_name": "Bash",
        }

    def record(self, tokens=150000, sidechain=False):
        return {"type": "assistant", "isSidechain": sidechain, "message": {
            "usage": {"input_tokens": tokens},
        }}

    def write_transcript(self, *records):
        self.transcript.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")

    def write_machine(self, threshold):
        path = self.home / ".claude" / "local" / "machine.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"context_save_at": threshold}), encoding="utf-8")

    def write_stamp(self, age=0, tokens=150000, state="nudged"):
        self.directory.mkdir(parents=True, exist_ok=True)
        self.stamp.write_text(f"{tokens} timestamp {state}\n", encoding="utf-8")
        modified = time.time() - age
        os.utime(self.stamp, (modified, modified))

    def run_nudge(self):
        result = self.run_hook("context_save_nudge.py", self.payload)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def assert_silent(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")

    def test_stamp_lock_timeout_is_silent(self):
        self.write_transcript(self.record())
        with mock.patch.object(self.nudge, "read_payload", return_value=self.payload), mock.patch.object(self.nudge, "hooks_home", return_value=self.home), mock.patch.object(self.nudge, "file_lock", side_effect=TimeoutError("busy")) as lock, mock.patch.object(self.nudge, "read_stamp", return_value=None) as read, contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(self.nudge.main(), 0)
        lock.assert_called_once_with(self.stamp, timeout=2.0, discard=True)
        read.assert_called_once_with(self.stamp)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    def test_transcript_timeout_is_diagnosed(self):
        with mock.patch.object(self.nudge, "read_payload", return_value=self.payload), mock.patch.object(self.nudge, "hooks_home", return_value=self.home), mock.patch.object(self.nudge, "transcript_tokens", side_effect=TimeoutError("transcript timed out")), contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(self.nudge.main(), 0)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "context-save-nudge: transcript timed out\n")
        self.assertFalse(self.stamp.with_name(self.stamp.name + ".lock").exists())

    def test_existing_stamp_keeps_lock_after_early_return(self):
        self.write_transcript(self.record())
        self.assertIsNotNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
        with mock.patch.object(self.nudge, "file_lock", side_effect=AssertionError("lock must not be taken on the early return")):
            self.assertIsNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
        self.assertTrue(self.stamp.exists())
        self.assertTrue(self.stamp.with_name(self.stamp.name + ".lock").exists())

    def test_stamp_lock_oserror_is_diagnosed(self):
        self.write_transcript(self.record())
        with mock.patch.object(self.nudge, "read_payload", return_value=self.payload), mock.patch.object(self.nudge, "hooks_home", return_value=self.home), mock.patch.object(self.nudge, "file_lock", side_effect=OSError("lock failed")), contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(self.nudge.main(), 0)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "context-save-nudge: lock failed\n")

    def test_stamp_reread_and_write_hold_lock(self):
        self.write_transcript(self.record())
        original_read, original_write = self.nudge.read_stamp, self.nudge.write_stamp

        def locked_call(function, *args):
            with self.assertRaises(TimeoutError):
                with file_lock(self.stamp, timeout=0):
                    self.fail("stamp is not locked")
            return function(*args)

        def read_stamp(*args):
            if read.call_count == 1:
                self.assertFalse(self.stamp.with_name(self.stamp.name + ".lock").exists())
                return original_read(*args)
            return locked_call(original_read, *args)

        with mock.patch.object(self.nudge, "read_payload", return_value=self.payload), mock.patch.object(self.nudge, "hooks_home", return_value=self.home), mock.patch.object(self.nudge, "read_stamp", side_effect=read_stamp) as read, mock.patch.object(self.nudge, "write_stamp", side_effect=lambda *args: locked_call(original_write, *args)) as write, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.nudge.main(), 0)
        self.assertEqual(read.call_count, 2)
        write.assert_called_once()
        self.assertTrue(self.stamp.with_name(self.stamp.name + ".lock").is_file())

    def test_decide_diagnoses_lock_error_only_when_errno_changes(self):
        self.write_transcript(self.record())
        errors = [OSError(37, "No locks available"), OSError(37, "No locks available"), OSError(28, "No space left")]
        with mock.patch.object(self.nudge, "file_lock", side_effect=errors), mock.patch.object(self.nudge, "write_stamp") as write, contextlib.redirect_stderr(io.StringIO()) as stderr:
            for index in range(3):
                self.assertIsNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
                self.assertEqual(len(stderr.getvalue().splitlines()), 1 if index < 2 else 2)
        write.assert_not_called()
        self.assertEqual(self.stamp.with_name(self.stamp.name + ".lock-error").read_text(encoding="utf-8"), "28")

    def test_lock_error_marker_write_failure_is_swallowed(self):
        self.write_transcript(self.record())
        error = OSError(28, "No space left")
        with mock.patch.object(self.nudge, "file_lock", side_effect=error), mock.patch.object(self.nudge, "atomic_write_text", side_effect=error), mock.patch.object(self.nudge, "diagnose") as diagnose:
            self.assertIsNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
        diagnose.assert_called_once_with(error)

    def test_successful_lock_clears_previous_error_marker(self):
        self.write_transcript(self.record())
        with mock.patch.object(self.nudge, "file_lock", side_effect=OSError(37, "No locks available")), contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
        marker = self.stamp.with_name(self.stamp.name + ".lock-error")
        self.assertTrue(marker.is_file())
        self.assertIsNotNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
        self.assertFalse(marker.exists())

    def test_successful_other_session_keeps_error_marker(self):
        self.write_transcript(self.record())
        with mock.patch.object(self.nudge, "file_lock", side_effect=OSError(37, "No locks available")), contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
        marker = self.stamp.with_name(self.stamp.name + ".lock-error")
        other = nudge_stamp(self.home, "other-session")
        self.assertIsNotNone(self.nudge.decide(other, self.payload, self.home, 150000))
        self.assertEqual(marker.read_text(encoding="utf-8"), "37")

    def test_housekeeping_preserves_marker_when_stamp_appears_before_lock(self):
        self.directory.mkdir(parents=True)
        marker = self.stamp.with_name(self.stamp.name + ".write-error")
        marker.write_text("13", encoding="utf-8")
        old = time.time() - 8 * 24 * 60 * 60
        os.utime(marker, (old, old))
        original_lock = self.nudge.file_lock

        @contextlib.contextmanager
        def lock(path, **kwargs):
            with original_lock(path, **kwargs):
                self.stamp.touch()
                yield

        with mock.patch.object(self.nudge, "file_lock", side_effect=lock):
            self.nudge.housekeeping(self.directory)
        self.assertTrue(self.stamp.exists())
        self.assertEqual(marker.read_text(encoding="utf-8"), "13")

    def test_housekeeping_reaps_only_old_orphan_error_markers(self):
        self.directory.mkdir(parents=True)
        for name, days in (("old.nudged.lock-error", 8), ("fresh.nudged.lock-error", 1),
                           ("live.nudged.lock-error", 8), ("live.nudged", 1)):
            path = self.directory / name
            path.touch()
            modified = time.time() - days * 24 * 60 * 60
            os.utime(path, (modified, modified))
        self.nudge.housekeeping(self.directory)
        self.assertEqual({path.name for path in self.directory.iterdir()}, {"fresh.nudged.lock-error", "live.nudged.lock-error", "live.nudged", "live.nudged.lock"})

    def test_save_marks_racing_nudge_saved_under_lock(self):
        previous = (time.time() - 2000, 150000, "nudged")
        original_write = self.nudge.write_stamp

        def write(stamp, tokens, state):
            with self.assertRaises(TimeoutError):
                with file_lock(stamp, timeout=0):
                    self.fail("saved stamp written without lock")
            original_write(stamp, tokens, state)

        with mock.patch.object(self.nudge, "read_stamp", side_effect=[None, previous]) as read, mock.patch.object(self.nudge, "is_save", return_value=True), mock.patch.object(self.nudge, "transcript_tokens", return_value=200000) as tokens, mock.patch.object(self.nudge, "write_stamp", side_effect=write) as saved:
            self.assertIsNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
        self.assertEqual(read.call_count, 2)
        tokens.assert_called_once()
        saved.assert_called_once_with(self.stamp, 200000, "saved")
        self.assertEqual(self.nudge.read_stamp(self.stamp)[2], "saved")

    def test_locked_no_action_discards_only_orphan_lock(self):
        old = (time.time() - 2000, 150000, "nudged")
        recent = (time.time(), 150000, "nudged")
        for stamp_exists in (False, True):
            if stamp_exists:
                self.write_stamp()
            with self.subTest(stamp_exists=stamp_exists), mock.patch.object(self.nudge, "read_stamp", side_effect=[old, recent]), mock.patch.object(self.nudge, "is_save", return_value=False), mock.patch.object(self.nudge, "transcript_tokens", return_value=200000), mock.patch.object(self.nudge, "write_stamp") as write, mock.patch.object(self.nudge, "housekeeping") as cleanup:
                self.assertIsNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
            write.assert_not_called()
            cleanup.assert_not_called()
            expected = {self.stamp.name, self.stamp.name + ".lock"} if stamp_exists else set()
            self.assertEqual({path.name for path in self.directory.iterdir()}, expected)

    def test_needs_tokens_matches_token_independent_gates(self):
        with mock.patch.object(self.nudge.time, "time", return_value=2000):
            for previous, saving, expected in ((None, True, False), (None, False, True),
                                               ((1101, 150000, "nudged"), False, False),
                                               ((1100, 150000, "nudged"), False, True),
                                               ((2000, 150000, "nudged"), True, True),
                                               ((2000, 150000, "saved"), False, True)):
                with self.subTest(previous=previous, saving=saving):
                    self.assertIs(self.nudge.needs_tokens(previous, saving), expected)
                    if not expected:
                        self.assertIsNone(self.nudge.stamp_action(previous, saving, None, 150000))

    def test_housekeeping_keeps_held_old_lock(self):
        lock = self.stamp.with_name(self.stamp.name + ".lock")
        with file_lock(self.stamp):
            modified = time.time() - 8 * 24 * 60 * 60
            os.utime(lock, (modified, modified))
            self.nudge.housekeeping(self.directory)
            self.assertTrue(lock.exists())
            self.write_stamp(age=8 * 24 * 60 * 60)
            self.nudge.housekeeping(self.directory)
            self.assertTrue(self.stamp.exists())
            self.assertTrue(lock.exists())

    def test_housekeeping_unlinks_stamp_while_locked(self):
        self.write_stamp(age=8 * 24 * 60 * 60)
        original_unlink = os.unlink
        attempts = []

        def unlink(path, *args, **kwargs):
            if Path(path) == self.stamp:
                with self.assertRaises(TimeoutError):
                    with file_lock(self.stamp, timeout=0):
                        self.fail("stamp removed without holding its lock")
                attempts.append(path)
            return original_unlink(path, *args, **kwargs)

        with mock.patch.object(os, "unlink", side_effect=unlink):
            self.nudge.housekeeping(self.directory)
        self.assertEqual(len(attempts), 1)
        self.assertFalse(self.stamp.exists())
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_housekeeping_preserves_stamp_refreshed_before_lock(self):
        self.write_stamp(age=8 * 24 * 60 * 60)

        @contextlib.contextmanager
        def refreshed_lock(path, timeout, discard):
            with file_lock(path, timeout=timeout, discard=discard):
                self.write_stamp()
                yield

        with mock.patch.object(self.nudge, "file_lock", side_effect=refreshed_lock):
            self.nudge.housekeeping(self.directory)
        self.assertTrue(self.stamp.exists())

    def test_quiet_paths_skip_lock_and_housekeeping(self):
        for previous, tokens, saving in ((None, 149999, False),
                                         ((time.time(), 150000, "nudged"), 300000, False),
                                         ((time.time(), 150000, "saved"), 200000, False)):
            with self.subTest(previous=previous, tokens=tokens, saving=saving), mock.patch.object(self.nudge, "read_stamp", return_value=previous), mock.patch.object(self.nudge, "is_save", return_value=saving), mock.patch.object(self.nudge, "transcript_tokens", return_value=tokens), mock.patch.object(self.nudge, "file_lock") as lock, mock.patch.object(self.nudge, "housekeeping") as cleanup:
                self.assertIsNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
            lock.assert_not_called()
            cleanup.assert_not_called()

    def test_transcript_is_read_once_before_lock(self):
        self.write_transcript(self.record())
        original_tokens = self.nudge.transcript_tokens

        def tokens(path):
            self.assertFalse(self.stamp.with_name(self.stamp.name + ".lock").exists())
            return original_tokens(path)

        with mock.patch.object(self.nudge, "transcript_tokens", side_effect=tokens) as read:
            self.assertIsNotNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
        read.assert_called_once_with(str(self.transcript))

    def test_locked_reread_prevents_stale_mutations(self):
        recent = (time.time(), 150000, "nudged")
        old = (time.time() - 1000, 150000, "nudged")
        for previous, current, saving, tokens in ((None, recent, False, 150000),
                                                  (old, None, True, 150000),
                                                  (old, recent, False, 70000)):
            with self.subTest(previous=previous, saving=saving, tokens=tokens), mock.patch.object(self.nudge, "read_stamp", side_effect=[previous, current]) as read, mock.patch.object(self.nudge, "is_save", return_value=saving), mock.patch.object(self.nudge, "transcript_tokens", return_value=tokens), mock.patch.object(self.nudge, "write_stamp") as write, mock.patch.object(Path, "unlink") as unlink, mock.patch.object(self.nudge, "housekeeping") as cleanup:
                self.assertIsNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
            self.assertEqual(read.call_count, 2)
            write.assert_not_called()
            self.assertEqual(unlink.call_args_list, [mock.call(missing_ok=True), mock.call(missing_ok=True)])
            cleanup.assert_not_called()

    def test_compaction_reset_discards_stale_token_count(self):
        previous = (time.time() - 2000, 150000, "nudged")
        with mock.patch.object(self.nudge, "read_stamp", side_effect=[previous, None]) as read, mock.patch.object(self.nudge, "is_save", return_value=False), mock.patch.object(self.nudge, "transcript_tokens", return_value=200000), mock.patch.object(self.nudge, "write_stamp") as write:
            self.assertIsNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
        self.assertEqual(read.call_count, 2)
        write.assert_not_called()
        self.assertEqual(list(self.directory.iterdir()), [])

    @unittest.skipIf(os.name == "nt", "Windows cannot unlink an open lock file")
    def test_rearm_unlinks_while_locked(self):
        self.write_stamp(age=1000)
        self.write_transcript(self.record(70000))
        lock = self.stamp.with_name(self.stamp.name + ".lock")
        original_unlink = Path.unlink
        attempts = []

        def unlink(path, *args, **kwargs):
            if path == lock:
                with self.assertRaises(TimeoutError):
                    with file_lock(self.stamp, timeout=0):
                        self.fail("lock file removed without holding its lock")
                attempts.append(path)
            return original_unlink(path, *args, **kwargs)

        with mock.patch.object(self.nudge, "read_payload", return_value=self.payload), mock.patch.object(self.nudge, "hooks_home", return_value=self.home), mock.patch.object(Path, "unlink", autospec=True, side_effect=unlink), contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(self.nudge.main(), 0)
        self.assertEqual(attempts, [lock])
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")
        self.assertFalse(lock.exists())

    def test_housekeeping_removes_only_old_stamp_locks(self):
        self.directory.mkdir(parents=True)
        for name, days in (("old.nudged.lock", 8), ("recent.nudged.lock", 1), ("live.nudged.lock", 8), ("live.nudged", 1), ("other.lock", 8)):
            path = self.directory / name
            path.touch()
            modified = time.time() - days * 24 * 60 * 60
            os.utime(path, (modified, modified))
        self.nudge.housekeeping(self.directory)
        self.assertEqual({path.name for path in self.directory.iterdir()}, {"recent.nudged.lock", "live.nudged.lock", "live.nudged", "other.lock"})

    def test_housekeeping_reaps_old_orphan_when_locking_unavailable(self):
        self.directory.mkdir(parents=True)
        for name, days in (("old.nudged.lock", 8), ("recent.nudged.lock", 1), ("live.nudged.lock", 8), ("live.nudged", 1)):
            path = self.directory / name
            path.touch()
            modified = time.time() - days * 24 * 60 * 60
            os.utime(path, (modified, modified))
        with mock.patch.object(self.nudge, "file_lock", side_effect=OSError(37, "No locks available")):
            self.nudge.housekeeping(self.directory)
        self.assertEqual({path.name for path in self.directory.iterdir()}, {"recent.nudged.lock", "live.nudged.lock", "live.nudged"})

    def test_no_payload(self):
        self.assert_silent(self.run_hook("context_save_nudge.py"))

    def test_missing_session_id(self):
        self.payload.pop("session_id")
        self.assert_silent(self.run_nudge())

    def test_invalid_session_id(self):
        for value in (None, 123, "", "  ", "../test-session", "a/b", "a\\b", "a.b", "a" * 81):
            with self.subTest(value=value):
                self.assertIsNone(self.nudge.normalize_session_id(value))
        self.payload["session_id"] = "../test-session"
        self.assert_silent(self.run_nudge())

    def test_session_id_is_stripped(self):
        self.assertEqual(self.nudge.normalize_session_id("A_0-" * 20), "A_0-" * 20)
        self.write_transcript(self.record())
        self.payload["session_id"] = "  test-session\n"
        self.assertTrue(self.run_nudge().stdout)
        self.assertTrue(self.stamp.is_file())

    def test_missing_transcript_path(self):
        self.payload.pop("transcript_path")
        self.assert_silent(self.run_nudge())

    def test_missing_transcript_file(self):
        self.assert_silent(self.run_nudge())

    def test_invalid_transcript_path(self):
        for value in (None, 5, [], str(self.home)):
            with self.subTest(value=value):
                self.assertIsNone(self.nudge.transcript_tokens(value))
        self.payload["transcript_path"] = str(self.home)
        self.assert_silent(self.run_nudge())

    def test_no_assistant_usage(self):
        self.write_transcript({"type": "user"}, self.record(sidechain=True),
                              {"type": "assistant", "message": {"usage": []}}, [], None)
        with self.transcript.open("a", encoding="utf-8") as handle:
            handle.write("not json\n")
        self.assert_silent(self.run_nudge())

    def test_latest_main_thread_usage_is_used(self):
        record = self.record(10000)
        record["message"]["usage"].update({
            "cache_read_input_tokens": 140000, "cache_creation_input_tokens": 123, "output_tokens": 456,
        })
        self.write_transcript(self.record(400000), record, self.record(900000, sidechain=True))
        self.assertIn("Context is at 150579 tokens", self.run_nudge().stdout)

    def test_invalid_usage_values_are_skipped(self):
        for value in (float("nan"), float("inf"), float("-inf"), True, False, "150000", None):
            for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"):
                with self.subTest(value=value, key=key):
                    invalid = self.record()
                    invalid["message"]["usage"][key] = value
                    self.write_transcript(self.record(160000), invalid)
                    self.assertEqual(self.nudge.transcript_tokens(str(self.transcript)), 160000)
        self.assertIn("Context is at 160000 tokens", self.run_nudge().stdout)

    def test_tail_discards_partial_first_line(self):
        partial = json.dumps(self.record(900000)).encode() + b"\n"
        padding = json.dumps({"type": "user", "message": "padding"}).encode() + b"\n"
        remaining = 262144 - len(partial)
        tail = partial + padding * (remaining // len(padding)) + b" " * (remaining % len(padding))
        self.transcript.write_bytes(b'{"padding":"' + b"x" * 300000 + tail)
        self.assertIsNone(self.nudge.transcript_tokens(str(self.transcript)))
        with self.transcript.open("ab") as handle:
            handle.write(b"\n" + json.dumps(self.record(170000)).encode() + b"\n")
        self.assertIn("Context is at 170000 tokens", self.run_nudge().stdout)

    def test_tail_grows_past_large_non_assistant_record(self):
        self.write_transcript(self.record(170000), {"type": "user", "message": "x" * 409600})
        self.assertIn("Context is at 170000 tokens", self.run_nudge().stdout)

    def test_large_transcript_without_assistant_is_silent(self):
        self.write_transcript({"type": "user", "message": "x" * 800000})
        self.assert_silent(self.run_nudge())

    def test_window_cap_streams_older_records(self):
        padding = {"type": "user", "message": "x" * 800000}
        with mock.patch.object(self.nudge, "MAX_TRANSCRIPT_WINDOW", 524288):
            self.write_transcript(self.record(180000), padding)
            self.assertEqual(self.nudge.transcript_tokens(str(self.transcript)), 180000)
            self.write_transcript(padding)
            self.assertIsNone(self.nudge.transcript_tokens(str(self.transcript)))

    def test_subagents_exit_before_file_reads(self):
        output, errors = io.StringIO(), io.StringIO()
        for key in ("agent_id",):
            with self.subTest(key=key), \
                    mock.patch.object(self.nudge, "read_payload", return_value={**self.payload, key: "test-agent"}), \
                    mock.patch.object(self.nudge, "transcript_tokens") as transcript, \
                    mock.patch.object(self.nudge, "load_machine") as machine, \
                    contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                self.assertEqual(self.nudge.main(), 0)
                transcript.assert_not_called()
                machine.assert_not_called()
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(errors.getvalue(), "")
        self.write_transcript(self.record())
        self.payload["agent_id"] = "test-agent"
        self.assert_silent(self.run_nudge())

    def test_disabled_threshold(self):
        self.write_transcript(self.record())
        self.write_machine(0)
        self.assert_silent(self.run_nudge())
        self.assertEqual({path.name for path in self.directory.iterdir()}, {".swept"})

    def test_agent_type_without_agent_id_still_nudges(self):
        self.write_transcript(self.record())
        self.payload["agent_type"] = "test-agent"
        self.assertTrue(self.run_nudge().stdout)

    def test_zero_usage_skips_record_and_preserves_stamp(self):
        self.write_stamp(age=1000)
        self.write_transcript(self.record(170000), self.record(0))
        self.assertIsNone(self.nudge.usage_tokens(json.dumps(self.record(0))))
        self.assertIn("Context is at 170000 tokens", self.run_nudge().stdout)
        self.assertTrue(self.stamp.exists())

    def test_unicode_line_separator_does_not_split_record(self):
        record = self.record(175000)
        record["message"]["content"] = "first\u2028second\u2029third\u0085fourth"
        self.transcript.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
        self.assertIn("Context is at 175000 tokens", self.run_nudge().stdout)
        with self.transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "user", "message": "x" * 800000}) + "\n")
        with mock.patch.object(self.nudge, "MAX_TRANSCRIPT_WINDOW", 524288):
            self.assertEqual(self.nudge.transcript_tokens(str(self.transcript)), 175000)

    def test_disable_value_table(self):
        for value, disabled in ((0, True), (0.0, True), (False, True), (-1, False),
                                ("0", False), (None, False), (True, False), (150000, False)):
            with self.subTest(value=value):
                self.assertIs(nudge_disabled(value), disabled)
                self.assertEqual(self.nudge.save_threshold(value), 0 if disabled else 150000)
        self.write_machine(False)
        self.write_transcript(self.record())
        self.assert_silent(self.run_nudge())

    def test_save_without_stamp_reads_transcript_and_stays_silent(self):
        self.payload.update({"tool_name": "Write", "tool_input": {"file_path": "F:/x/HANDOFF-2026-09-14-a.md"}})
        self.assert_silent(self.run_nudge())
        with mock.patch.object(self.nudge, "read_payload", return_value=self.payload), \
                mock.patch.object(self.nudge, "transcript_tokens", return_value=200000) as transcript, \
                mock.patch.dict(os.environ, {"CLAUDE_HOOKS_HOME": str(self.home)}):
            self.assertEqual(self.nudge.main(), 0)
            transcript.assert_called_once_with(str(self.transcript))
        self.assertFalse(self.stamp.exists())
        self.assertEqual({path.name for path in self.directory.iterdir()}, {".swept"})

    def test_unrelated_write_is_not_a_save(self):
        self.write_transcript(self.record())
        self.payload.update({"tool_name": "Write", "tool_input": {"file_path": "F:/x/notes.md"}})
        self.assertTrue(self.run_nudge().stdout)

    def test_bash_call_is_never_a_save(self):
        self.write_transcript(self.record())
        self.payload["tool_input"] = {"file_path": "F:/x/HANDOFF-test.md"}
        self.assertTrue(self.run_nudge().stdout)

    def test_plan_path_and_payload_validation(self):
        for path, expected in ((str(self.home / ".claude/plans/a.md"), True),
                               ("~/.claude/plans/subdir/a.md", True),
                               ("~/.claude/plans-other/a.md", False),
                               ("~/.claude/plans/../a.md", False), (None, False), (5, False)):
            with self.subTest(path=path):
                payload = {"tool_name": "Edit", "tool_input": {"file_path": path}}
                self.assertIs(self.nudge.is_save(payload, self.home), expected)
        self.assertFalse(self.nudge.is_save({"tool_name": "Write", "tool_input": None}, self.home))

    def test_stamp_failure_never_nudges_and_marker_gates_diagnostic(self):
        self.write_transcript(self.record())
        original_write = self.nudge.atomic_write_text
        marker = self.stamp.with_name(self.stamp.name + ".write-error")
        for all_paths in (True, False):
            def write(path, content):
                if all_paths or path == self.stamp:
                    raise OSError(13, "denied")
                return original_write(path, content)

            with self.subTest(all_paths=all_paths), mock.patch.object(self.nudge, "atomic_write_text", side_effect=write), contextlib.redirect_stderr(io.StringIO()) as stderr:
                contexts = [self.nudge.decide(self.stamp, self.payload, self.home, 150000) for _ in range(5)]
            self.assertEqual([value is not None for value in contexts], [False] * 5)
            self.assertEqual(len(stderr.getvalue().splitlines()), 5 if all_paths else 1)
            self.assertEqual(marker.exists(), not all_paths)

    def test_stamp_removal_rearms_write_error_notification(self):
        self.nudge.write_stamp(self.stamp, 150000, "nudged")
        old = time.time() - 2000
        os.utime(self.stamp, (old, old))
        original_write = self.nudge.atomic_write_text
        marker = self.stamp.with_name(self.stamp.name + ".write-error")

        def write(path, content):
            if path == self.stamp:
                raise OSError(13, "denied")
            return original_write(path, content)

        with mock.patch.object(self.nudge, "atomic_write_text", side_effect=write), mock.patch.object(self.nudge, "transcript_tokens", side_effect=[200000, 20000, 200000]), contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertIsNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
            self.assertEqual(marker.read_text(encoding="utf-8"), "13")
            self.assertIsNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
            self.assertFalse(self.stamp.exists())
            self.assertFalse(marker.exists())
            self.assertIsNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
        self.assertEqual(len(stderr.getvalue().splitlines()), 2)

    def test_stamp_write_failure_is_silent_and_diagnosed_once(self):
        self.write_transcript(self.record())
        original_write = self.nudge.atomic_write_text

        def write(path, content):
            if path == self.stamp:
                raise OSError(28, "write failed")
            return original_write(path, content)

        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(self.nudge, "read_payload", return_value=self.payload), \
                mock.patch.object(self.nudge, "atomic_write_text", side_effect=write), \
                mock.patch.dict(os.environ, {"CLAUDE_HOOKS_HOME": str(self.home)}), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            self.assertEqual(self.nudge.main(), 0)
            self.assertEqual(output.getvalue(), "")
            first = output.getvalue(), errors.getvalue()
            self.assertEqual(self.nudge.main(), 0)
        self.assertEqual((output.getvalue(), errors.getvalue()), first)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn("write failed", errors.getvalue())

    def test_decide_never_nudges_on_stamp_write_failure(self):
        self.write_transcript(self.record())
        original_write = self.nudge.atomic_write_text

        def write(path, content):
            if path == self.stamp:
                raise OSError(28, "write failed")
            return original_write(path, content)

        with mock.patch.object(self.nudge, "atomic_write_text", side_effect=write), contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertIsNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
            self.assertIsNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
        self.assertEqual(len(stderr.getvalue().splitlines()), 1)

    def test_successful_stamp_write_clears_error_marker(self):
        self.write_transcript(self.record())
        original_write = self.nudge.atomic_write_text

        def write(path, content):
            if path == self.stamp:
                raise OSError(28, "write failed")
            return original_write(path, content)

        marker = self.stamp.with_name(self.stamp.name + ".write-error")
        with mock.patch.object(self.nudge, "atomic_write_text", side_effect=write), contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
        self.assertEqual(marker.read_text(encoding="utf-8"), "28")
        self.assertIsNotNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
        self.assertIsNone(self.nudge.decide(self.stamp, self.payload, self.home, 150000))
        self.assertTrue(self.stamp.exists())
        self.assertFalse(marker.exists())

    def test_housekeeping_reaps_only_old_orphan_write_errors(self):
        self.directory.mkdir(parents=True)
        for name, days in (("old.nudged.write-error", 8), ("fresh.nudged.write-error", 1),
                           ("live.nudged.write-error", 8), ("live.nudged", 1)):
            path = self.directory / name
            path.touch()
            modified = time.time() - days * 24 * 60 * 60
            os.utime(path, (modified, modified))
        self.nudge.housekeeping(self.directory)
        self.assertEqual({path.name for path in self.directory.iterdir()}, {"fresh.nudged.write-error", "live.nudged.write-error", "live.nudged", "live.nudged.lock"})

    def test_write_stamp_reports_success(self):
        self.assertTrue(self.nudge.write_stamp(self.stamp, 150000, "nudged"))
        self.assertEqual(self.nudge.read_stamp(self.stamp)[1:], (150000, "nudged"))

    def test_saved_state_rearms_below_half(self):
        self.write_stamp(state="saved")
        self.write_transcript(self.record(70000))
        self.assert_silent(self.run_nudge())
        self.assertFalse(self.stamp.exists())

    def test_save_precedes_rearm(self):
        self.write_stamp(age=1000)
        self.write_transcript(self.record(70000))
        self.payload.update({"tool_name": "Write", "tool_input": {"file_path": "handoff.md"}})
        self.assert_silent(self.run_nudge())
        self.assertRegex(self.stamp.read_text(encoding="utf-8"), r"\A70000 \S+ saved\n\Z")

    def test_legacy_stamp_defaults_to_nudged(self):
        self.write_stamp()
        self.stamp.write_text("150000 timestamp\n", encoding="utf-8")
        self.assertEqual(self.nudge.read_stamp(self.stamp)[1:], (150000, "nudged"))

    def test_float_threshold(self):
        self.assertEqual(self.nudge.save_threshold(150000.5), 150000.5)
        self.write_machine(150000.5)
        self.write_transcript(self.record(150001))
        self.assertIn("Context is at 150001 tokens, past the 150000 token save threshold.", self.run_nudge().stdout)

    def test_invalid_threshold_uses_default(self):
        for value in (None, -1, "100000", True, [], {}, float("nan"), float("inf")):
            with self.subTest(value=value):
                self.assertEqual(self.nudge.save_threshold(value), 150000)
        for value in (0, 0.0, 150000, 150000.5):
            with self.subTest(value=value):
                self.assertEqual(self.nudge.save_threshold(value), value)
        self.write_machine(True)
        self.write_transcript(self.record())
        self.assertIn("past the 150000 token save threshold.", self.run_nudge().stdout)


    def test_invalid_session_exits_before_loading_machine(self):
        with mock.patch.object(self.nudge, "read_payload", return_value={"session_id": "../invalid"}), \
                mock.patch.object(self.nudge, "load_machine") as load:
            self.assertEqual(self.nudge.main(), 0)
            load.assert_not_called()

    def test_rearm_below_half(self):
        self.write_stamp(age=1000)
        self.write_transcript(self.record(74999))
        self.assert_silent(self.run_nudge())
        self.assertFalse(self.stamp.exists())


    def test_handoff_write_marks_stamp_saved(self):
        self.write_stamp()
        self.write_transcript(self.record(170000))
        self.payload.update({"tool_name": "Write", "tool_input": {"file_path": "F:/x/HANDOFF-2026-09-14-a.md"}})
        self.assert_silent(self.run_nudge())
        self.assertRegex(self.stamp.read_text(encoding="utf-8"), r"\A170000 \S+ saved\n\Z")


    def test_saved_session_below_growth_threshold_is_silent(self):
        self.write_stamp(age=1000, state="saved")
        self.write_transcript(self.record(299999))
        self.assert_silent(self.run_nudge())


    def test_saved_session_above_growth_threshold_nudges(self):
        self.write_stamp(age=60, state="saved")
        self.write_transcript(self.record(300001))
        self.assertIn("Context is at 300001 tokens", self.run_nudge().stdout)
        self.assertRegex(self.stamp.read_text(encoding="utf-8"), r"\A300001 \S+ nudged\n\Z")


    def test_saved_session_at_growth_threshold_nudges(self):
        self.write_stamp(age=60, state="saved")
        self.write_transcript(self.record(300000))
        self.assertTrue(self.run_nudge().stdout)


    def test_plan_edit_marks_stamp_saved(self):
        self.write_stamp()
        self.write_transcript(self.record(180000))
        self.payload.update({"tool_name": "Edit", "tool_input": {"file_path": "~/.claude/plans/plan.md"}})
        self.assert_silent(self.run_nudge())
        self.assertRegex(self.stamp.read_text(encoding="utf-8"), r"\A180000 \S+ saved\n\Z")


    def test_multiedit_handoff_is_a_save(self):
        self.write_stamp(age=1000)
        self.write_transcript(self.record(180000))
        self.payload.update({"tool_name": "MultiEdit", "tool_input": {"file_path": "F:\\x\\project_handoff.md"}})
        self.assert_silent(self.run_nudge())
        self.assertTrue(self.stamp.read_text(encoding="utf-8").endswith(" saved\n"))


    def test_unparsable_stamp_uses_zero_tokens_and_nudged_state(self):
        self.write_stamp()
        self.stamp.write_text("invalid stamp\n", encoding="utf-8")
        _, tokens, state = self.nudge.read_stamp(self.stamp)
        self.assertEqual((tokens, state), (0, "nudged"))


    def test_stamp_read_errors_count_as_absent(self):
        for error in (FileNotFoundError(), PermissionError(), OSError("read failed")):
            for operation in ("stat", "read_text"):
                with self.subTest(error=error, operation=operation):
                    stamp = mock.Mock()
                    stamp.stat.return_value.st_mtime = time.time()
                    getattr(stamp, operation).side_effect = error
                    self.assertIsNone(self.nudge.read_stamp(stamp))

    def test_rearm_ignores_stamp_removed_concurrently(self):
        self.write_transcript(self.record(70000))
        stamp = mock.Mock()
        stamp.name = self.stamp.name
        stamp.parent = self.directory
        stamp.stat.return_value.st_mtime = time.time() - 1000
        stamp.read_text.return_value = "150000 timestamp nudged"
        with mock.patch.object(self.nudge, "read_payload", return_value=self.payload), \
                mock.patch.object(self.nudge, "nudge_stamp", return_value=stamp), \
                mock.patch.object(self.nudge, "file_lock", return_value=contextlib.nullcontext()), \
                mock.patch.dict(os.environ, {"CLAUDE_HOOKS_HOME": str(self.home)}):
            self.assertEqual(self.nudge.main(), 0)
        stamp.unlink.assert_called_once_with(missing_ok=True)

    def test_plan_save_does_not_suppress_renudge(self):
        self.write_stamp(age=1000)
        self.write_transcript(self.record())
        plans = self.home / ".claude" / "plans"
        plans.mkdir()
        (plans / "plan.md").write_text("Saved plan.\n", encoding="utf-8")
        self.assertTrue(self.run_nudge().stdout)

    def test_old_stamp_below_threshold_is_silent(self):
        self.write_stamp(age=901)
        self.write_transcript(self.record(90000))
        old = self.home / "HANDOFF-old.md"
        old.write_text("Older save.\n", encoding="utf-8")
        modified = time.time() - 2000
        os.utime(old, (modified, modified))
        self.assert_silent(self.run_nudge())
        self.assertEqual(self.stamp.read_text(encoding="utf-8"), "150000 timestamp nudged\n")

    def test_old_stamp_at_threshold_renudges(self):
        self.write_stamp(age=901)
        self.write_transcript(self.record())
        self.assertTrue(self.run_nudge().stdout)
        self.assertGreater(self.stamp.stat().st_mtime, time.time() - 10)


    def test_recent_stamp_skips_transcript_read(self):
        self.write_stamp()
        self.assertFalse(self.transcript.exists())
        self.assert_silent(self.run_nudge())
        with mock.patch.object(self.nudge, "read_payload", return_value=self.payload), \
                mock.patch.object(self.nudge, "transcript_tokens") as transcript, \
                mock.patch.dict(os.environ, {"CLAUDE_HOOKS_HOME": str(self.home)}):
            self.assertEqual(self.nudge.main(), 0)
            transcript.assert_not_called()

    def test_nudge_explains_rotation_and_keeps_working(self):
        self.write_transcript(self.record())
        context = json.loads(self.run_nudge().stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(context.startswith("Context is at 150000 tokens, past the 150000 token save threshold."))
        self.assertIn("Tell the user in one line in your reply", context)
        self.assertIn("past the rotation point", context)
        self.assertIn("/clear followed by resume continues from that handoff with a small context", context)
        self.assertIn("continue the task from where it was without asking", context)
        self.assertTrue(context.endswith("The user did not type this; it comes from the context_save_nudge hook."))

    def test_at_threshold_fires_exact_text_and_stamp(self):
        self.write_transcript(self.record())
        result = self.run_nudge()
        self.assertEqual(json.loads(result.stdout), {"hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": "Context is at 150000 tokens, past the 150000 token save threshold. Run the save skill with the handoff trigger now: write HANDOFF-YYYY-MM-DD-<topic>.md in the working folder with the Write tool (the hook recognises the save by that write). Tell the user in one line in your reply that the session is past the rotation point and that /clear followed by resume continues from that handoff with a small context. Then continue the task from where it was without asking. The user did not type this; it comes from the context_save_nudge hook.",
        }})
        self.assertRegex(self.stamp.read_text(encoding="utf-8"),
                         r"\A150000 \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?\+00:00 nudged\n\Z")
        self.assert_silent(self.run_nudge())

    def test_below_threshold(self):
        self.write_transcript(self.record(149999))
        self.assert_silent(self.run_nudge())
        self.assertFalse(self.stamp.exists())
        self.assertEqual({path.name for path in self.directory.iterdir()}, {".swept"})

    def test_due_sweep_removes_old_stamps_below_threshold(self):
        self.directory.mkdir(parents=True)
        now = time.time()
        for name, days in (("old.nudged", 8), ("old.nudged.lock", 8), ("old.json", 8), ("recent.nudged", 1), ("keep.txt", 8)):
            path = self.directory / name
            path.write_text("test\n", encoding="utf-8")
            modified = now - days * 24 * 60 * 60
            os.utime(path, (modified, modified))
        nested = self.directory / "directory.nudged"
        nested.mkdir()
        os.utime(nested, (now - 8 * 24 * 60 * 60,) * 2)
        self.write_transcript(self.record(149999))
        self.assert_silent(self.run_nudge())
        self.assertFalse((self.directory / "old.nudged").exists())
        self.assertFalse((self.directory / "old.nudged.lock").exists())
        self.assertFalse(self.stamp.with_name(self.stamp.name + ".lock").exists())
        self.write_transcript(self.record())
        self.assertTrue(self.run_nudge().stdout)
        self.assertEqual({path.name for path in self.directory.iterdir()}, {
            "test-session.nudged", "test-session.nudged.lock", "old.json", "recent.nudged", "keep.txt", "directory.nudged", ".swept",
        })

    def test_fresh_sweep_marker_skips_housekeeping(self):
        self.write_stamp(age=8 * 24 * 60 * 60)
        marker = self.directory / ".swept"
        marker.touch()
        recent = time.time() - 1
        os.utime(marker, (recent, recent))
        with mock.patch.object(self.nudge, "housekeeping") as cleanup:
            self.nudge.sweep_if_due(self.directory)
        cleanup.assert_not_called()
        self.assertTrue(self.stamp.exists())

    def test_old_sweep_marker_runs_housekeeping(self):
        self.write_stamp(age=8 * 24 * 60 * 60)
        marker = self.directory / ".swept"
        marker.touch()
        old = time.time() - 25 * 60 * 60
        os.utime(marker, (old, old))
        self.nudge.sweep_if_due(self.directory)
        self.assertEqual(list(self.directory.iterdir()), [marker])
        self.assertGreater(marker.stat().st_mtime, old)

    def test_future_sweep_marker_runs_housekeeping(self):
        self.write_stamp(age=8 * 24 * 60 * 60)
        marker = self.directory / ".swept"
        marker.touch()
        future = time.time() + 24 * 60 * 60
        os.utime(marker, (future, future))
        self.write_transcript(self.record(149999))
        self.assert_silent(self.run_nudge())
        self.assertFalse(self.stamp.exists())
        self.assertLess(abs(marker.stat().st_mtime - time.time()), 60)

    def test_disabled_threshold_still_sweeps(self):
        self.write_machine(0)
        self.write_stamp(age=8 * 24 * 60 * 60, state="saved")
        self.assert_silent(self.run_nudge())
        self.assertEqual({path.name for path in self.directory.iterdir()}, {".swept"})

    def test_nested_plan_is_not_a_save(self):
        self.write_stamp(age=1000)
        self.write_transcript(self.record())
        nested = self.home / ".claude" / "plans" / "nested"
        nested.mkdir(parents=True)
        (nested / "plan.md").write_text("Nested plan.\n", encoding="utf-8")
        self.assertTrue(self.run_nudge().stdout)

    def test_unexpected_exception_has_one_line_diagnostic(self):
        self.write_transcript(self.record())
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(self.nudge, "read_payload", return_value=self.payload), \
                mock.patch.object(self.nudge, "load_machine", side_effect=OSError("read failed\nsecond line")), \
                mock.patch.dict(os.environ, {"CLAUDE_HOOKS_HOME": str(self.home)}), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            self.assertEqual(self.nudge.main(), 0)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(errors.getvalue(), "context-save-nudge: read failed second line\n")


class TurnProgressTests(HookCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=self.home)
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.progress = self.home / ".claude" / "local" / "progress"
        self.state_path = self.progress / "sample-session.json"
        self.env_path = self.state_path.with_suffix(".env")
        self.log = self.progress / "log.jsonl"

    def event(self, name, *, limit=3.0, **payload):
        return self.run_hook("turn_progress.py", {
            "hook_event_name": name, "session_id": "sample-session", **payload,
        }, limit=limit)

    def cli(self, *args, command="set"):
        return subprocess.run(
            [sys.executable, str(HOOK_DIR / "turn_progress.py"), command, *args],
            env={**os.environ, "CLAUDE_HOOKS_HOME": str(self.home)},
            capture_output=True, text=True, encoding="utf-8", check=False, timeout=scaled(5),
        )

    def set_progress(self, *args):
        result = self.cli("--session", "sample-session", *args)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def fields(self):
        return dict(line.split("=", 1) for line in self.env_path.read_text(encoding="utf-8").splitlines())

    def assert_title(self, result, title):
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertTrue(result.stdout.isascii())
        self.assertEqual(json.loads(result.stdout), {"terminalSequence": f"\x1b]2;{title}\x07"})

    def test_terminal_title_forms_with_pinned_time(self):
        import turn_progress

        now = 1_700_000_000
        payload = {
            "session_id": "sample-session", "cwd": str(self.home / "project"),
            "tool_name": "Bash", "tool_input": {"command": "python 'turn_progress.py' set"},
        }
        cases = (
            ("PostToolUse", "working", 180, 0, "~40%"),
            ("PostToolUse", "working", 1, 0, "~95%"),
            ("PostToolUse", "working", 0, 0, "~95%"),
            ("PostToolUse", "working", None, 0, "…"),
            ("PostToolUse", "working", None, 3601, "…"),
            ("PostToolUse", "working", -1801, 0, "…"),
            ("Stop", "waiting", 180, 0, "⏳ ~40%"),
            ("Stop", "waiting", None, 0, "⏳"),
            ("Stop", "waiting", -1801, 0, "⏳"),
            ("Stop", "done", None, 0, "✓"),
        )
        with (
            mock.patch.dict(os.environ, {"CLAUDE_HOOKS_HOME": str(self.home)}),
            mock.patch.object(turn_progress, "now", return_value=now),
            mock.patch.object(turn_progress, "read_payload", return_value=payload),
        ):
            for event, phase, left, age, suffix in cases:
                with self.subTest(event=event, phase=phase, left=left, age=age):
                    payload["hook_event_name"] = event
                    state = json.dumps({
                        "state": phase, "started_at": now - 120, "updated_at": now - age,
                        "eta_at": now + left if left is not None else None,
                    })
                    atomic_write_text(self.state_path, state)
                    with contextlib.redirect_stdout(io.StringIO()) as output:
                        turn_progress.hook()
                    self.assertTrue(output.getvalue().isascii())
                    self.assertEqual(json.loads(output.getvalue()), {"terminalSequence": f"\x1b]2;project {suffix}\x07"})
                    self.assertEqual(self.state_path.read_text(encoding="utf-8"), state)
        self.assertFalse(self.env_path.exists())
        self.assertFalse(self.log.exists())

    def test_stop_without_state_uses_cwd_or_claude_without_writing(self):
        self.assert_title(self.event("Stop", cwd=str(self.home / "project")), "project ✓")
        for payload in ({}, {"cwd": ""}, {"cwd": 1}, {"cwd": "\u200b \x1b"}):
            with self.subTest(payload=payload):
                self.assert_title(self.event("Stop", **payload), "Claude ✓")
        self.assertFalse(self.progress.exists())

    def test_stop_title_uses_main_repo_for_worktree(self):
        repo = self.home / "mainrepo"
        worktree = repo / ".claude" / "worktrees" / "feature-wt"
        gitdir = repo / ".git" / "worktrees" / worktree.name
        gitdir.mkdir(parents=True)
        subfolder = worktree / "src"
        subfolder.mkdir(parents=True)
        for target in (str(gitdir), "../../../.git/worktrees/feature-wt"):
            (worktree / ".git").write_text(f"gitdir: {target}\n", encoding="utf-8")
            for cwd in (worktree, subfolder):
                with self.subTest(target=target, cwd=cwd):
                    self.assert_title(self.event("Stop", cwd=str(cwd)), "mainrepo ✓")

    def test_stop_title_uses_repo_for_subfolder(self):
        repo = self.home / "repo"
        (repo / ".git").mkdir(parents=True)
        cwd = repo / "src" / "deep"
        cwd.mkdir(parents=True)
        self.assert_title(self.event("Stop", cwd=str(cwd)), "repo ✓")

    def test_stop_title_uses_bare_repo_for_worktree(self):
        gitdir = self.home / "store.git" / "worktrees" / "wt"
        gitdir.mkdir(parents=True)
        worktree = self.home / "wt"
        worktree.mkdir()
        (worktree / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
        self.assert_title(self.event("Stop", cwd=str(worktree)), "store ✓")

    def test_stop_title_uses_submodule_folder(self):
        repo = self.home / "repo"
        (repo / ".git" / "modules" / "sub").mkdir(parents=True)
        submodule = repo / "sub"
        cwd = submodule / "src"
        cwd.mkdir(parents=True)
        (submodule / ".git").write_text("gitdir: ../.git/modules/sub\n", encoding="utf-8")
        self.assert_title(self.event("Stop", cwd=str(cwd)), "sub ✓")

    def test_stop_title_uses_folder_for_damaged_git_file(self):
        repo = self.home / "repo"
        cwd = repo / "src"
        cwd.mkdir(parents=True)
        for contents in (b"garbage\n", b"gitdir: \n", b"\xff\n"):
            with self.subTest(contents=contents):
                (repo / ".git").write_bytes(contents)
                self.assert_title(self.event("Stop", cwd=str(cwd)), "repo ✓")

    def test_prompt_title_preserves_context_and_uses_ascii_only_when_enabled(self):
        import shlex
        import turn_progress

        payload = {
            "hook_event_name": "UserPromptSubmit", "session_id": "sample-session",
            "cwd": str(self.home / "  pr\x1bo\u200bject \u00a0 ☃  "),
        }
        executable = self.home / "répertoire" / "python"
        interpreter = shlex.quote(executable.as_posix())
        hook_path = shlex.quote((HOOK_DIR / "turn_progress.py").as_posix())
        context = {"hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": f'Progress row: for multi-step work run "{interpreter} {hook_path} set --session sample-session --desc <ten words> --steps <done>/<total> --minutes <left>" at the start and when a step finishes; add --waiting before ending a turn with background work still running.',
        }}
        with (
            mock.patch.dict(os.environ, {"CLAUDE_HOOKS_HOME": str(self.home)}),
            mock.patch.object(sys, "executable", str(executable)),
            mock.patch.object(turn_progress, "read_payload", return_value=payload),
        ):
            with contextlib.redirect_stdout(io.StringIO()) as enabled:
                turn_progress.hook()
            atomic_write_text(self.progress.parent / "machine.json", '{"terminal_title": false}')
            with contextlib.redirect_stdout(io.StringIO()) as disabled:
                turn_progress.hook()
        self.assertTrue(enabled.getvalue().isascii())
        self.assertEqual(json.loads(enabled.getvalue()), {**context, "terminalSequence": "\x1b]2;project ☃ …\x07"})
        self.assertEqual(disabled.getvalue(), json.dumps(context, ensure_ascii=False) + "\n")

    def test_damaged_title_file_keeps_prompt_context(self):
        title_path = self.progress.parent / "titles" / "sample-session.txt"
        title_path.parent.mkdir(parents=True)
        title_path.write_bytes(b"\xff")
        result = self.event("UserPromptSubmit", prompt="keep tracking")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(list(json.loads(result.stdout)), ["hookSpecificOutput"])
        self.assertEqual(read_json_test(self.state_path)["state"], "working")

    def test_post_tool_use_ignores_other_commands_tools_and_disabled_titles(self):
        command = {"command": 'python "turn_progress.py" set'}
        for tool, tool_input in (
            ("Bash", {"command": "python other.py set"}),
            ("Bash", {"command": "python turn_progress.py setup"}),
            ("Bash", {"command": 1}),
            ("Write", command),
        ):
            with self.subTest(tool=tool, tool_input=tool_input):
                result = self.event("PostToolUse", tool_name=tool, tool_input=tool_input)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        for flag in ("terminal_title", "progress_line"):
            atomic_write_text(self.progress.parent / "machine.json", json.dumps({flag: False}))
            for event in ("PostToolUse", "Stop"):
                result = self.event(event, tool_name="Bash", tool_input=command)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertFalse(self.progress.exists())

    def test_post_tool_use_titles_damaged_state_without_writing(self):
        atomic_write_text(self.state_path, '{"state":')
        result = self.event("PostToolUse", tool_name="Bash", tool_input={"command": "python turn_progress.py set"})
        self.assert_title(result, "Claude ✓")
        self.assertEqual(self.state_path.read_text(encoding="utf-8"), '{"state":')
        self.assertFalse(self.env_path.exists())

    def test_title_command_sets_and_clears_the_session_base(self):
        cwd = str(self.home / "project")
        title_path = self.progress.parent / "titles" / "sample-session.txt"
        result = self.cli("--session", "sample-session", "--name", "  Mé\x1bmo\u200b \u00a0 ☃  ", command="title")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "title set: Mémo ☃\n", ""))
        self.assertEqual(title_path.read_text(encoding="utf-8"), "Mémo ☃")
        result = self.event("UserPromptSubmit", cwd=cwd)
        self.assertEqual(json.loads(result.stdout)["terminalSequence"], "\x1b]2;Mémo ☃ …\x07")
        tool_input = {"command": 'python "turn_progress.py" title'}
        self.assert_title(self.event("PostToolUse", cwd=cwd, tool_name="PowerShell", tool_input=tool_input), "Mémo ☃ …")

        result = self.cli("--session", "sample-session", "--name", "", command="title")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "title cleared\n", ""))
        self.assertFalse(title_path.exists())
        self.assert_title(self.event("PostToolUse", cwd=cwd, tool_name="Bash", tool_input=tool_input), "project …")

    def test_title_command_refuses_overlong_names_and_invalid_sessions(self):
        for session, name, message in (
            ("sample-session", "a" * 61, "name must be at most 60 characters"),
            ("../invalid", "project", "invalid session id"),
        ):
            with self.subTest(session=session, name=name):
                result = self.cli("--session", session, "--name", name, command="title")
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertEqual(len(result.stderr.splitlines()), 1)
                self.assertIn(message, result.stderr)
        self.assertFalse((self.progress.parent / "titles").exists())

    def test_prompt_submit_prunes_old_titles_except_for_the_active_session(self):
        titles = self.progress.parent / "titles"
        for name in ("sample-session", "stale", "recent"):
            atomic_write_text(titles / f"{name}.txt", name)
        old = int(time.time()) - 8 * 86400
        for name in ("sample-session", "stale"):
            os.utime(titles / f"{name}.txt", (old, old))
        result = self.event("UserPromptSubmit")
        self.assertEqual(json.loads(result.stdout)["terminalSequence"], "\x1b]2;sample-session …\x07")
        self.assertEqual(sorted(path.name for path in titles.glob("*.txt")), ["recent.txt", "sample-session.txt"])

    def test_prompt_submit_creates_state_and_emits_context(self):
        prompt = '<command-args label="value > here">one  two three</command-args>\nfour five six seven eight nine ten eleven twelve'
        result = self.event("UserPromptSubmit", prompt=prompt)
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "UserPromptSubmit")
        flags = "--session sample-session --desc <ten words> --steps <done>/<total> --minutes <left>"
        self.assertIn(Path(sys.executable).as_posix(), output["additionalContext"])
        self.assertIn((HOOK_DIR / "turn_progress.py").as_posix(), output["additionalContext"])
        self.assertIn(f" set {flags}\" at the start and when a step finishes; add --waiting", output["additionalContext"])
        description = "one two three four five six seven eight nine ten"
        state = read_json_test(self.state_path)
        self.assertEqual(state["description"], description)
        self.assertIsNone(state["first_estimate_minutes"])
        self.assertEqual(self.fields(), {
            "STATE": "working", "DESC": description, "STARTED_AT": str(state["started_at"]),
            "FINISHED_AT": "", "STEPS_DONE": "0", "STEPS_TOTAL": "0", "ETA_AT": "",
            "UPDATED_AT": str(state["started_at"]),
        })

    def test_notification_prompts_preserve_live_states_and_start_fresh_otherwise(self):
        import turn_progress

        stale = self.progress / "stale.json"
        atomic_write_text(stale, "{}")
        now = int(time.time())
        old = now - 8 * 86400
        os.utime(stale, (old, old))
        for prompt in (
            "<task-notification> <task-id>example</task-id>", "<system-reminder> example",
            "<agent-message> example", 'Another Claude session sent a message. <agent-message from="x">example</agent-message>',
        ):
            for status in ("working", "waiting", "done", None):
                with self.subTest(prompt=prompt, state=status):
                    if status is None:
                        self.state_path.unlink()
                        self.env_path.unlink()
                    else:
                        state = {
                            "state": status, "description": "existing prompt", "started_at": now - 120,
                            "finished_at": now - 60 if status == "done" else None,
                            "steps_done": 2, "steps_total": 5, "first_estimate_minutes": 10,
                            "minutes": 6, "estimated_at": now - 70, "eta_at": now + 290,
                        }
                        turn_progress.save_state(self.state_path, state, now - 60)
                        for path in (self.state_path, self.env_path):
                            os.utime(path, (old, old))
                        before = self.fields()

                    result = self.event("UserPromptSubmit", prompt=f" \n\t{prompt}")
                    self.assertEqual((result.returncode, result.stderr), (0, ""))
                    output = json.loads(result.stdout)["hookSpecificOutput"]
                    self.assertEqual(output["hookEventName"], "UserPromptSubmit")
                    self.assertIn("--session sample-session", output["additionalContext"])
                    self.assertFalse(stale.exists())
                    after = read_json_test(self.state_path)
                    if status in ("working", "waiting"):
                        refreshed = after["updated_at"]
                        self.assertGreaterEqual(refreshed, now)
                        self.assertEqual(after, {**state, "updated_at": refreshed})
                        self.assertEqual(self.fields(), {**before, "UPDATED_AT": str(refreshed)})
                    else:
                        self.assertEqual((after["state"], after["description"]), ("working", "background update"))
                        self.assertGreaterEqual(after["started_at"], now)
                        self.assertEqual((after["steps_done"], after["steps_total"]), (0, 0))
                        self.assertIsNone(after["first_estimate_minutes"])
                        self.assertIsNone(after["finished_at"])
                        self.assertIs(after["background"], True)
                        self.assertEqual(self.fields()["DESC"], "background update")

    def test_notification_markup_inside_a_user_prompt_starts_a_new_turn(self):
        atomic_write_text(self.state_path, '{"state": "working", "started_at": 1000}')
        prompt = "Explain the <task-notification> markup"
        result = self.event("UserPromptSubmit", prompt=prompt)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        state = read_json_test(self.state_path)
        self.assertEqual(state["description"], prompt)
        self.assertGreater(state["started_at"], 1000)

    def test_prose_about_an_agent_message_without_the_tag_starts_a_new_turn(self):
        atomic_write_text(self.state_path, json.dumps({
            "state": "waiting", "started_at": 1000, "updated_at": int(time.time()),
        }))
        prompt = "Another Claude session sent a message about this test"
        result = self.event("UserPromptSubmit", prompt=prompt)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        state = read_json_test(self.state_path)
        self.assertEqual((state["state"], state["description"]), ("working", prompt))
        self.assertGreater(state["started_at"], 1000)
        self.assertNotIn("background", state)

    def test_prompt_description_keeps_other_angle_bracket_text(self):
        for prompt in (
            "fix Promise<void> handling", "why does x<y and y>z fail", "why does <command-args> show up empty?",
        ):
            with self.subTest(prompt=prompt):
                result = self.event("UserPromptSubmit", prompt=prompt)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertEqual(read_json_test(self.state_path)["description"], prompt)
                self.assertEqual(self.fields()["DESC"], prompt)

    def test_user_command_prompts_start_fresh_and_log_completion(self):
        cases = (
            (
                "<command-name>/code-review</command-name> <command-message>code-review</command-message> "
                "<command-args>medium</command-args>", "/code-review medium",
            ),
            ("<command-message>review this</command-message> review request", "review request"),
            ("  <command-message>review this</command-message>", "prompt"),
            ("<local-command-stdout>command output</local-command-stdout>", "command output"),
            ("<bash-input>git status</bash-input>", "git status"),
        )
        for count, (prompt, description) in enumerate(cases, start=1):
            with self.subTest(prompt=prompt):
                atomic_write_text(self.state_path, json.dumps({
                    "state": "done", "started_at": 1000, "finished_at": 1050, "background": True,
                }))
                result = self.event("UserPromptSubmit", prompt=prompt)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                state = read_json_test(self.state_path)
                self.assertEqual((state["state"], state["description"]), ("working", description))
                self.assertGreater(state["started_at"], 1000)
                self.assertNotIn("background", state)
                self.assertEqual(self.fields()["DESC"], description)

                result = self.event("Stop")
                self.assert_title(result, "Claude ✓")
                rows = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(len(rows), count)
                self.assertEqual(rows[-1]["started_at"], state["started_at"])

    def test_notification_preserves_live_rows_only_through_both_age_limits(self):
        import turn_progress

        now = 1_700_000_000
        with (
            mock.patch.dict(os.environ, {"CLAUDE_HOOKS_HOME": str(self.home)}),
            mock.patch.object(turn_progress, "now", return_value=now),
            mock.patch.object(turn_progress, "read_payload", return_value={
                "hook_event_name": "UserPromptSubmit", "session_id": "sample-session",
                "prompt": "<task-notification> example",
            }),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            for status in ("working", "waiting"):
                for update_age, total_age, keep in (
                    (43199, 86400, True), (43200, 86400, True), (43201, 86400, False), (None, 86400, False),
                    (60, 172799, True), (60, 172800, True), (60, 172801, False),
                ):
                    with self.subTest(state=status, update_age=update_age, total_age=total_age):
                        state = turn_progress.fresh_state("previous turn", now - total_age)
                        state["state"] = status
                        if update_age is not None:
                            state["updated_at"] = now - update_age
                        atomic_write_text(self.state_path, json.dumps(state))
                        turn_progress.hook()
                        if keep:
                            self.assertEqual(read_json_test(self.state_path), {**state, "updated_at": now})
                            self.assertEqual(self.fields()["UPDATED_AT"], str(now))
                        else:
                            state = read_json_test(self.state_path)
                            self.assertEqual((state["state"], state["description"]), ("working", "background update"))
                            self.assertEqual((state["started_at"], state["updated_at"]), (now, now))
                            self.assertIs(state["background"], True)

    def test_repeated_notifications_extend_the_lifetime_of_a_live_row(self):
        import turn_progress

        now = 1_700_000_000
        state = {
            "state": "waiting", "started_at": now - 86400, "updated_at": now - 11 * 3600,
            "description": "previous turn", "steps_done": "legacy", "steps_total": 3,
        }
        atomic_write_text(self.state_path, json.dumps(state))
        self.env_path.write_bytes(b"\xff")
        expected = {**turn_progress.fresh_state("previous turn", state["started_at"]), **state, "steps_done": 0}
        with (
            mock.patch.dict(os.environ, {"CLAUDE_HOOKS_HOME": str(self.home)}),
            mock.patch.object(turn_progress, "now") as clock,
            mock.patch.object(turn_progress, "read_payload", return_value={
                "hook_event_name": "UserPromptSubmit", "session_id": "sample-session",
                "prompt": "<task-notification> example",
            }),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            for updated_at in (now, now + 2 * 3600):
                clock.return_value = updated_at
                turn_progress.hook()
                self.assertEqual(read_json_test(self.state_path), {**expected, "updated_at": updated_at})
                self.assertEqual(self.fields(), {
                    "STATE": "waiting", "DESC": "previous turn", "STARTED_AT": str(state["started_at"]),
                    "FINISHED_AT": "", "STEPS_DONE": "0", "STEPS_TOTAL": "3", "ETA_AT": "",
                    "UPDATED_AT": str(updated_at),
                })

    def test_stop_skips_background_updates_and_logs_the_next_user_prompt(self):
        atomic_write_text(self.state_path, '{"state": "done", "started_at": 1000, "finished_at": 1050}')
        previous_row = {"session_id": "previous", "first_estimate_minutes": None}
        atomic_write_text(self.log, json.dumps(previous_row) + "\n")
        before = self.log.read_bytes()

        result = self.event("UserPromptSubmit", prompt="<task-notification> example")
        self.assertEqual(result.returncode, 0, result.stderr)
        for restart in (False, True):
            if restart:
                self.set_progress("--waiting")
                self.assertIs(read_json_test(self.state_path)["background"], True)
                self.set_progress("--desc", "background work")
            result = self.event("Stop")
            self.assert_title(result, "Claude ✓")
            state = read_json_test(self.state_path)
            self.assertEqual(state["state"], "done")
            self.assertIs(state["background"], True)
            self.assertEqual(self.log.read_bytes(), before)

        result = self.event("UserPromptSubmit", prompt="finish this")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("background", read_json_test(self.state_path))
        result = self.event("Stop")
        self.assert_title(result, "Claude ✓")
        rows = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], previous_row)
        self.assertEqual(rows[1]["session_id"], "sample-session")

    def test_stop_logs_background_work_after_steps_or_minutes(self):
        for args, expected in (
            (("--desc", "background work"), []),
            (("--steps", "1/3"), [None]),
            (("--minutes", "5"), [5]),
        ):
            with self.subTest(args=args):
                self.log.unlink(missing_ok=True)
                atomic_write_text(self.state_path, '{"state": "done", "started_at": 1000, "finished_at": 1050}')
                result = self.event("UserPromptSubmit", prompt="<task-notification> example")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.set_progress(*args)

                state = read_json_test(self.state_path)
                result = self.event("Stop")
                self.assert_title(result, "Claude ✓")
                if expected:
                    self.assertNotIn("background", state)
                    rows = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
                    self.assertEqual([row["first_estimate_minutes"] for row in rows], expected)
                else:
                    self.assertIs(state["background"], True)
                    self.assertFalse(self.log.exists())

    def test_stop_marks_done_and_logs_once(self):
        self.event("UserPromptSubmit", prompt="finish this")
        for _ in range(2):
            result = self.event("Stop")
            self.assert_title(result, "Claude ✓")
        state = read_json_test(self.state_path)
        self.assertEqual(state["state"], "done")
        self.assertEqual(self.fields()["FINISHED_AT"], str(state["finished_at"]))
        self.assertEqual([json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()], [{
            "session_id": "sample-session", "started_at": state["started_at"],
            "finished_at": state["finished_at"], "actual_minutes": (state["finished_at"] - state["started_at"]) / 60,
            "first_estimate_minutes": None,
        }])

    def test_held_log_and_unrelated_session_locks_allow_state_writes(self):
        with file_lock(self.log), file_lock(self.progress / "unrelated.json"):
            result = self.event("UserPromptSubmit", prompt="keep tracking")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("--session sample-session", json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"])
            self.assertEqual(read_json_test(self.state_path)["state"], "working")
            self.assertEqual((self.fields()["STATE"], self.fields()["DESC"]), ("working", "keep tracking"))
            self.set_progress("--steps", "1/2")

            started = time.monotonic()
            result = self.event("Stop", limit=4.5)
            self.assertGreaterEqual(time.monotonic() - started, 1.8)
            self.assert_title(result, "Claude ✓")
            state = read_json_test(self.state_path)
            self.assertEqual(state["state"], "done")
            self.assertEqual(self.fields()["STATE"], "done")
            self.assertEqual(self.fields()["FINISHED_AT"], str(state["finished_at"]))
            self.assertFalse(self.log.exists())

    def test_log_keeps_last_200_rows_and_removes_legacy_descriptions(self):
        self.event("UserPromptSubmit", prompt="finish this")
        self.log.write_text("".join(
            json.dumps({"session_id": f"old-{index}", "description": "old prompt"}) + "\n"
            for index in range(205)
        ), encoding="utf-8")
        result = self.event("Stop")
        self.assert_title(result, "Claude ✓")
        rows = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["session_id"] for row in rows], [f"old-{index}" for index in range(6, 205)] + ["sample-session"])
        self.assertTrue(all("description" not in row for row in rows))

    def test_stop_leaves_waiting_state_alone(self):
        self.set_progress("--waiting", "--desc", "background task")
        before = self.state_path.read_bytes(), self.env_path.read_bytes()
        result = self.event("Stop")
        self.assert_title(result, "Claude ⏳")
        self.assertEqual((self.state_path.read_bytes(), self.env_path.read_bytes()), before)
        self.assertFalse(self.log.exists())

    def test_stop_replaces_invalid_state_without_logging(self):
        for raw in ('{"state":', '{"description": "old prompt"}'):
            with self.subTest(raw=raw):
                atomic_write_text(self.state_path, raw)
                now = int(time.time())
                result = self.event("Stop")
                self.assert_title(result, "Claude ✓")
                state = read_json_test(self.state_path)
                self.assertGreaterEqual(state["started_at"], now)
                self.assertEqual(state["finished_at"], state["started_at"])
                self.assertEqual((state["state"], state["description"]), ("done", "prompt"))
                fields = self.fields()
                self.assertEqual((fields["STATE"], fields["DESC"], fields["ETA_AT"]), ("done", "prompt", ""))
                self.assertEqual(fields["FINISHED_AT"], str(state["finished_at"]))
                self.assertFalse(self.log.exists())

    def test_stop_logs_progress_with_damaged_optional_fields(self):
        import turn_progress

        atomic_write_text(self.state_path, json.dumps({
            "state": "working", "started_at": 1000, "finished_at": "x", "steps_done": {},
            "steps_total": 2.5, "eta_at": "soon", "description": 5, "first_estimate_minutes": float("nan"),
            "minutes": -1, "estimated_at": float("inf"), "updated_at": 1000.5,
        }))
        state = turn_progress.read_state(self.state_path)
        self.assertEqual((state["state"], state["started_at"], state["description"]), ("working", 1000, ""))
        self.assertEqual((state["steps_done"], state["steps_total"]), (0, 0))
        for field in ("finished_at", "eta_at", "first_estimate_minutes"):
            self.assertIsNone(state[field])
        self.assertTrue({"minutes", "estimated_at", "updated_at"}.isdisjoint(state))

        result = self.event("Stop")
        self.assert_title(result, "Claude ✓")
        state = read_json_test(self.state_path)
        self.assertEqual((state["state"], state["description"], state["steps_done"]), ("done", "", 0))
        row, = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual((row["session_id"], row["started_at"], row["finished_at"]), (
            "sample-session", 1000, state["finished_at"],
        ))

    def test_directory_at_state_path_fails_without_sleeping(self):
        import turn_progress

        self.state_path.mkdir(parents=True)
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"CLAUDE_HOOKS_HOME": str(self.home)}),
            mock.patch.object(sys, "argv", ["turn_progress.py"]),
            mock.patch.object(turn_progress, "read_payload", return_value={
                "hook_event_name": "UserPromptSubmit", "session_id": "sample-session",
                "prompt": "<task-notification> example",
            }),
            mock.patch.object(turn_progress, "save_state", wraps=turn_progress.save_state) as save,
            mock.patch.object(turn_progress, "sleep") as sleep,
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(turn_progress.main(), 0)
        save.assert_called_once()
        sleep.assert_not_called()
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))

        result = self.cli("--session", "sample-session", "--steps", "1/2")
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn("Could not update progress", result.stderr)
        self.assertTrue(self.state_path.is_dir())

    def test_permanent_read_errors_are_content_damage_without_sleeping(self):
        import turn_progress

        for error in (IsADirectoryError("directory"), NotADirectoryError("invalid parent")):
            with (
                self.subTest(error=error),
                mock.patch.object(Path, "read_text", side_effect=error) as reader,
                mock.patch.object(turn_progress, "sleep") as sleep,
            ):
                self.assertEqual(turn_progress.read_state(self.state_path), {})
                reader.assert_called_once_with(encoding="utf-8")
                sleep.assert_not_called()

    def test_transient_read_errors_keep_existing_progress_files(self):
        import turn_progress

        history_path = self.progress / "job-times.json"
        atomic_write_text(history_path, '{"build": [1800]}')
        self.set_progress("--desc", "existing prompt", "--steps", "1/5", "--job", "build")
        paths = (self.state_path, self.env_path, history_path)
        before = tuple(path.read_bytes() for path in paths)
        read_text = Path.read_text

        permission_error = PermissionError("sharing violation\nfile busy")
        io_error = OSError(errno.EIO, "read failed")
        update_steps = ["set", "--session", "sample-session", "--steps", "2/5"]
        finish_job = ["set", "--session", "sample-session", "--job-done", "build"]
        cases = (
            (self.state_path, update_steps, "Stop", permission_error),
            (self.state_path, [], "Stop", permission_error),
            (self.state_path, [], "UserPromptSubmit", permission_error),
            (history_path, finish_job, "Stop", permission_error),
            (self.state_path, update_steps, "Stop", io_error),
            (self.state_path, finish_job, "Stop", io_error),
            (self.state_path, [], "Stop", io_error),
            (self.state_path, [], "UserPromptSubmit", io_error),
            (history_path, update_steps, "Stop", io_error),
            (history_path, finish_job, "Stop", io_error),
        )
        for blocked_path, args, event, error in cases:
            with self.subTest(path=blocked_path.name, args=args, event=event, error=error):
                def blocked_read(path, *read_args, **kwargs):
                    if path == blocked_path:
                        raise error
                    return read_text(path, *read_args, **kwargs)

                stdout = io.StringIO()
                stderr = io.StringIO()
                with (
                    mock.patch.dict(os.environ, {"CLAUDE_HOOKS_HOME": str(self.home)}),
                    mock.patch.object(sys, "argv", ["turn_progress.py", *args]),
                    mock.patch.object(turn_progress, "read_payload", return_value={
                        "hook_event_name": event, "session_id": "sample-session",
                        "prompt": "<task-notification> example",
                    }),
                    mock.patch.object(Path, "read_text", autospec=True, side_effect=blocked_read) as reader,
                    mock.patch.object(turn_progress, "sleep") as sleep,
                    contextlib.redirect_stdout(stdout),
                    contextlib.redirect_stderr(stderr),
                ):
                    self.assertEqual(turn_progress.main(), 1 if args else 0)
                self.assertEqual(reader.call_args_list.count(mock.call(blocked_path, encoding="utf-8")), 5)
                self.assertAlmostEqual(sum(call.args[0] for call in sleep.call_args_list), 0.5)
                self.assertEqual(stdout.getvalue(), "")
                if args:
                    message = " ".join(str(error).split())
                    self.assertEqual(stderr.getvalue().splitlines(), [f"Could not update progress ({message})"])
                else:
                    self.assertEqual(stderr.getvalue(), "")
                self.assertEqual(tuple(path.read_bytes() for path in paths), before)
                self.assertFalse(self.log.exists())

    def test_invalid_and_unhandled_payloads_are_silent(self):
        for raw in ('{"session_id":', '[]', '{"hook_event_name":"UserPromptSubmit"}'):
            with self.subTest(raw=raw):
                result = self.run_hook("turn_progress.py", raw=raw)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        for event in ("PostToolUse", "PreToolUse"):
            result = self.event(event)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertFalse(self.progress.exists())

    def test_cli_preserves_unset_fields_and_first_estimate(self):
        self.set_progress("--desc", "first description", "--steps", "1/5", "--minutes", "20", "--waiting")
        before = read_json_test(self.state_path)
        self.set_progress("--steps", "2/5")
        after = read_json_test(self.state_path)
        self.assertEqual(after, {**before, "state": "working", "steps_done": 2, "updated_at": after["updated_at"]})
        self.set_progress("--minutes", "5")
        self.assertEqual(read_json_test(self.state_path)["first_estimate_minutes"], 20)

    def test_cli_after_done_starts_fresh_with_the_previous_description(self):
        self.set_progress("--desc", "previous description", "--steps", "2/3", "--minutes", "20", "--job", "previous build")
        old = read_json_test(self.state_path)
        old.update(state="done", started_at=old["started_at"] - 120, finished_at=old["started_at"] - 60)
        atomic_write_text(self.state_path, json.dumps(old))

        now = int(time.time())
        self.set_progress("--waiting")
        state = read_json_test(self.state_path)
        self.assertGreaterEqual(state["started_at"], now)
        self.assertEqual(state["description"], "previous description")
        self.assertEqual(state["state"], "waiting")
        self.assertIsNone(state["finished_at"])
        self.assertIsNone(state["first_estimate_minutes"])
        self.assertTrue({"minutes", "estimated_at", "job"}.isdisjoint(state))
        self.assertEqual((self.fields()["STEPS_DONE"], self.fields()["STEPS_TOTAL"], self.fields()["ETA_AT"]), ("0", "0", ""))
        self.set_progress("--desc", "current description", "--minutes", "5")
        self.assertEqual(read_json_test(self.state_path)["first_estimate_minutes"], 5)
        self.assertEqual(self.fields()["DESC"], "current description")

    def test_cli_replaces_invalid_state_and_applies_arguments(self):
        for raw in ('{"state":', '{"description": "old prompt"}'):
            with self.subTest(raw=raw):
                atomic_write_text(self.state_path, raw)
                now = int(time.time())
                self.set_progress("--steps", "1/3", "--minutes", "4")
                state = read_json_test(self.state_path)
                self.assertGreaterEqual(state["started_at"], now)
                self.assertEqual(state["first_estimate_minutes"], 4)
                fields = self.fields()
                self.assertEqual((fields["STATE"], fields["DESC"]), ("working", "prompt"))
                self.assertEqual((fields["STEPS_DONE"], fields["STEPS_TOTAL"]), ("1", "3"))
                self.assertEqual(fields["ETA_AT"], str(int(state["estimated_at"]) + 240))

    def test_cli_fills_missing_optional_fields_and_keeps_existing_progress(self):
        legacy = {
            "state": "working", "started_at": 1000, "description": "existing prompt",
            "steps_done": "1", "steps_total": 5, "updated_at": "unknown",
        }
        atomic_write_text(self.state_path, json.dumps(legacy))
        self.set_progress("--waiting")
        state = read_json_test(self.state_path)
        self.assertEqual((state["started_at"], state["description"]), (1000, "existing prompt"))
        self.assertEqual((state["steps_done"], state["steps_total"]), (0, 5))
        self.assertEqual(self.fields()["STEPS_DONE"], "0")
        for field in ("first_estimate_minutes", "finished_at", "eta_at"):
            self.assertIsNone(state[field])

        atomic_write_text(self.state_path, json.dumps(legacy))
        self.set_progress("--steps", "2/5")
        state = read_json_test(self.state_path)
        self.assertEqual((state["started_at"], state["description"]), (1000, "existing prompt"))
        self.assertEqual((state["steps_done"], state["steps_total"]), (2, 5))
        self.assertIsNone(state["first_estimate_minutes"])

    def test_cli_reports_bad_arguments_in_one_line(self):
        for args in (("--session", "sample-session", "--steps", "6/5"),
                     ("--session", "sample-session", "--minutes", "-1"),
                     ("--desc", "missing session")):
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertFalse(self.progress.exists())

    def test_cli_reports_unexpected_update_errors_in_one_line(self):
        import turn_progress

        stdout = io.StringIO()
        stderr = io.StringIO()
        message = "bad state" + "x" * 191
        error = ValueError("bad\x00 state\n\r\t\x1b\u2028" + "x" * 191 + "discarded tail")
        with (
            mock.patch.dict(os.environ, {"CLAUDE_HOOKS_HOME": str(self.home)}),
            mock.patch.object(sys, "argv", ["turn_progress.py", "set", "--session", "sample-session"]),
            mock.patch.object(turn_progress, "read_state", side_effect=error),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(turn_progress.main(), 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue().splitlines(), [f"turn_progress.py set: could not update progress (ValueError: {message})"])

    def test_env_description_collapses_whitespace_and_preserves_literal_punctuation(self):
        self.set_progress("--desc", "don't\x1frun \"npm test\"")
        self.assertEqual(self.fields()["DESC"], "don't run \"npm test\"")
        self.set_progress("--desc", "one\\ two$ \x60three\x60\nf\u200dour \x1bfive")
        self.assertEqual(self.fields()["DESC"], "one two$ \x60three\x60 four five")

    def test_calibration_needs_five_estimates_and_clamps_the_ratio(self):
        self.progress.mkdir(parents=True)
        for count, ratio, expected in ((5, 2, 1200), (4, 2, 600), (5, 10, 1800), (5, 0.1, 300)):
            with self.subTest(count=count, ratio=ratio):
                row = {"first_estimate_minutes": 10, "actual_minutes": 10 * ratio}
                self.log.write_text((json.dumps(row) + "\n") * count, encoding="utf-8")
                now = int(time.time())
                self.set_progress("--minutes", "10")
                self.assertAlmostEqual(int(self.fields()["ETA_AT"]), now + expected, delta=3)

    def test_running_job_median_wins_and_completion_keeps_last_ten(self):
        self.progress.mkdir(parents=True)
        path = self.progress / "job-times.json"
        durations = [1200, 1800, 2400] + [1800] * 7
        path.write_text(json.dumps({"build": durations}), encoding="utf-8")
        now = int(time.time())
        self.set_progress("--job", "build", "--waiting")
        self.assertAlmostEqual(int(self.fields()["ETA_AT"]), now + 1800, delta=3)
        self.set_progress("--job-done", "build")
        updated = read_json_test(path)["build"]
        self.assertEqual(updated[:-1], durations[1:])
        self.assertGreaterEqual(updated[-1], 0)
        self.assertEqual(self.fields()["ETA_AT"], "")

    def test_job_completion_preserves_other_jobs_raw_history(self):
        history_path = self.progress / "job-times.json"
        atomic_write_text(history_path, '{"build": [10, 20], "lint": "oops", "docs": [5, "x"]}')
        self.set_progress("--job", "build")
        self.set_progress("--job-done", "build")
        history = read_json_test(history_path)
        duration, = history["build"][2:]
        self.assertIn(type(duration), (int, float))
        self.assertGreaterEqual(duration, 0)
        self.assertEqual(history, {"build": [10, 20, duration], "lint": "oops", "docs": [5, "x"]})

    def test_set_discards_malformed_running_job(self):
        atomic_write_text(self.state_path, json.dumps({
            "state": "working", "started_at": 1000, "job": {"name": "build"},
        }))
        self.set_progress("--steps", "1/2")
        self.assertNotIn("job", read_json_test(self.state_path))
        self.set_progress("--job-done", "build")
        self.assertFalse((self.progress / "job-times.json").exists())

    def test_model_and_job_eta_precedence(self):
        atomic_write_text(self.progress / "job-times.json", json.dumps({"build": [1800], "lint": [60]}))
        for estimated_at, job_name, expected in (
            (None, "build", 2900),
            (1000, "build", 2900),
            (1000, "lint", 1600),
            (1100, "build", 1700),
            (1200, "build", 1800),
        ):
            with self.subTest(estimated_at=estimated_at, job_name=job_name):
                state = {"state": "working", "started_at": 900, "job": {"name": job_name, "started_at": 1100}}
                if estimated_at is not None:
                    state.update(minutes=10, estimated_at=estimated_at)
                atomic_write_text(self.state_path, json.dumps(state))
                self.set_progress("--steps", "1/3")
                self.assertEqual(self.fields()["ETA_AT"], str(expected))

    def test_job_history_recovers_from_invalid_content(self):
        history_path = self.progress / "job-times.json"
        for raw, previous, median_seconds, other_jobs in (
            ('{"build":', [], None, {}),
            ('[120, 240]', [], None, {}),
            ('{"build": [120, "invalid", 240], "other": "invalid"}', [120, 240], 180, {"other": "invalid"}),
        ):
            with self.subTest(raw=raw):
                atomic_write_text(history_path, raw)
                self.set_progress("--job", "build")
                state = read_json_test(self.state_path)
                eta = "" if median_seconds is None else str(int(state["job"]["started_at"]) + median_seconds)
                self.assertEqual(self.fields()["ETA_AT"], eta)
                self.assertEqual(history_path.read_text(encoding="utf-8"), raw)

                self.set_progress("--job-done", "build")
                history = read_json_test(history_path)
                updated = history.pop("build")
                self.assertEqual(history, other_jobs)
                self.assertEqual(updated[:-1], previous)
                self.assertGreaterEqual(updated[-1], 0)
                self.assertEqual(self.fields()["ETA_AT"], "")

    def test_prompt_submit_prunes_only_stale_session_files(self):
        self.progress.mkdir(parents=True)
        old = time.time() - 8 * 86400
        for filename in ("stale.json", "stale.env", "recent.json", "job-times.json", "log.jsonl"):
            path = self.progress / filename
            path.touch()
            if filename != "recent.json":
                os.utime(path, (old, old))
        result = self.event("UserPromptSubmit", prompt="  ")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.fields()["DESC"], "prompt")
        self.assertFalse((self.progress / "stale.json").exists())
        self.assertFalse((self.progress / "stale.env").exists())
        for filename in ("recent.json", "job-times.json", "log.jsonl"):
            self.assertTrue((self.progress / filename).exists())


class NativeShellTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix=TEST_TEMP_PREFIX)
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        if os.name == "nt":
            pathext = mock.patch.dict(os.environ, PATHEXT=".exe")
            pathext.start()
            self.addCleanup(pathext.stop)

    def make_executable(self, directory, name="bash"):
        path = self.base / directory / (name + ".exe" if os.name == "nt" else name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        if os.name != "nt":
            path.chmod(0o755)
        return path

    def test_prefers_first_path_match(self):
        first = self.make_executable("first")
        second = self.make_executable("second")
        with mock.patch.dict(os.environ, PATH=os.pathsep.join(map(str, (first.parent, second.parent)))):
            self.assertEqual(native_shell("bash"), str(first))

    @unittest.skipUnless(os.name == "nt", "requires Windows WSL launcher paths")
    def test_skips_launchers_for_later_path_match(self):
        native = self.make_executable("native")
        for directory in ("System32", "sYsNaTiVe", "wInDoWsApPs"):
            with self.subTest(directory=directory):
                launcher = self.make_executable(directory)
                with mock.patch.dict(os.environ, PATH=os.pathsep.join(map(str, (launcher.parent, native.parent)))):
                    self.assertEqual(native_shell("bash"), str(native))

    @unittest.skipUnless(os.name == "nt", "requires Windows WSL launcher paths")
    def test_returns_none_with_only_launchers_and_no_git(self):
        directories = [str(self.make_executable(directory).parent) for directory in ("System32", "Sysnative", "WindowsApps")]
        which = shutil.which
        with (
            mock.patch.dict(os.environ, PATH=os.pathsep.join(directories)),
            mock.patch.object(shutil, "which", side_effect=lambda name, **kwargs: None if os.path.basename(name) == "git" else which(name, **kwargs)),
        ):
            self.assertIsNone(native_shell("bash"))

    @unittest.skipUnless(os.name == "nt", "requires Windows executable search rules")
    def test_ignores_shell_in_current_directory(self):
        current = self.make_executable("current")
        native = self.make_executable("native")
        empty = self.base / "empty"
        empty.mkdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(current.parent)
        which = shutil.which
        with mock.patch.dict(os.environ, PATH=os.pathsep.join((str(empty), str(native.parent)))):
            os.environ.pop("NoDefaultCurrentDirectoryInExePath", None)
            self.assertEqual(native_shell("bash"), str(native))
            os.environ["PATH"] = str(current.parent)
            self.assertEqual(native_shell("bash"), str(current))
            with mock.patch.object(shutil, "which", side_effect=lambda name, **kwargs: None if os.path.basename(name) == "git" else which(name, **kwargs)):
                os.environ["PATH"] = str(empty)
                self.assertIsNone(native_shell("bash"))
                os.environ["PATH"] = os.pathsep + str(empty)
                self.assertIsNone(native_shell("bash"))

    @unittest.skipUnless(os.name == "nt", "requires Windows executable search rules")
    def test_ignores_git_in_current_directory(self):
        current = self.make_executable("bin", "git").parent
        self.make_executable("bin", "sh")
        empty = self.base / "empty"
        empty.mkdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(current)
        with mock.patch.dict(os.environ, PATH=str(empty)):
            os.environ.pop("NoDefaultCurrentDirectoryInExePath", None)
            self.assertIsNone(native_shell("sh"))

    @unittest.skipUnless(os.name == "nt", "requires Git for Windows paths")
    def test_falls_back_to_git_shells(self):
        for layout, git_dir in (("cmd", "cmd"), ("mingw64", "mingw64/bin"), ("bin", "bin")):
            with self.subTest(layout=layout):
                git = self.make_executable(f"{layout}/{git_dir}", "git")
                usr_bin = f"{layout}/usr/bin"
                bash = self.make_executable(usr_bin)
                sh = self.make_executable(usr_bin, "sh")
                if layout != "bin":
                    bash = self.make_executable(f"{layout}/bin")
                with mock.patch.dict(os.environ, PATH=str(git.parent)):
                    self.assertEqual(native_shell("bash"), str(bash))
                    self.assertEqual(native_shell("sh"), str(sh))


@unittest.skipUnless(native_shell("bash"), "status line requires a native Bash on PATH, not a WSL launcher")
class ProgressStatusLineTests(unittest.TestCase):
    payload = {
        "session_id": "progress-test", "current_dir": "/demo/project", "model": {"display_name": "Claude"},
        "context_window": {"used_percentage": 40, "total_input_tokens": 1200, "total_output_tokens": 300},
        "cost": {"total_cost_usd": 0.25},
    }
    first_row = (
        "\x1b[1;38;5;75mproject\x1b[0m  \x1b[38;5;244mClaude\x1b[0m  "
        "\x1b[38;5;114m████\x1b[38;5;240m░░░░░░\x1b[38;5;114m 40%\x1b[0m  "
        "\x1b[38;5;108m$0.25\x1b[0m  \x1b[38;5;146m↑1.2K ↓0.3K\x1b[0m"
    )

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix=TEST_TEMP_PREFIX)
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.progress = self.home / ".claude" / "local" / "progress"
        self.now = int(time.time())

    def run_statusline(self, **state):
        if state:
            fields = {
                "STATE": "working", "DESC": "takeoff rename, source files", "STARTED_AT": self.now - 510,
                "FINISHED_AT": "", "STEPS_DONE": 3, "STEPS_TOTAL": 5, "ETA_AT": "", "UPDATED_AT": self.now,
                **state,
            }
            atomic_write_text(self.progress / "progress-test.env", "".join(f"{key}={value}\n" for key, value in fields.items()))
        env = {**os.environ, "HOME": self.home.as_posix(), "CLAUDE_HOOKS_HOME": self.home.as_posix()}
        env.pop("STATUSLINE_DEBUG", None)
        shell = native_shell("bash")
        if os.name == "nt":
            env["PATH"] = os.path.dirname(shell) + os.pathsep + env.get("PATH", "")
        result = subprocess.run(
            [shell, (REPO / "claude" / "statusline-command.sh").as_posix()],
            cwd=self.home, env=env, input=json.dumps(self.payload).encode("utf-8"),
            capture_output=True, check=False, timeout=scaled(10),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        return result.stdout

    def visible_rows(self, **state):
        output = self.run_statusline(**state).decode("utf-8")
        first, second = output.split("\n")
        self.assertEqual(first, self.first_row)
        return re.sub(r"\x1b\[[0-9;]*m", "", second)

    def test_without_progress_first_row_is_byte_identical(self):
        self.assertEqual(self.run_statusline(), self.first_row.encode("utf-8"))

    def test_working_estimate_shows_steps_bar_and_minutes(self):
        second = self.visible_rows(ETA_AT=self.now + 330)
        self.assertRegex(second, r"^takeoff rename, source files · step 3/5 · ~[0-9]+% █{6}░{4} · ~6m$")

    def test_overdue_estimate_shows_due_now_then_whole_minutes_over(self):
        second = self.visible_rows(ETA_AT=self.now - 25)
        self.assertIn("~95% █████████░ · due now", second)
        second = self.visible_rows(ETA_AT=self.now - 70)
        self.assertIn("~95% █████████░ · over by 1m", second)

    def test_stale_progress_dims_then_expires(self):
        for state, age, eta, minutes in (
            ("working", 2450, self.now - 1850, 40),
            ("waiting", 3950, "", 65),
        ):
            with self.subTest(state=state):
                output = self.run_statusline(STATE=state, UPDATED_AT=self.now - age, ETA_AT=eta).decode("utf-8")
                self.assertEqual(output, f"{self.first_row}\n\x1b[38;5;240mtakeoff rename, source files · no update for {minutes}m\x1b[0m")
        output = self.run_statusline(STATE="waiting", UPDATED_AT=self.now - 43230, ETA_AT=self.now + 60)
        self.assertEqual(output, self.first_row.encode("utf-8"))

    def test_done_row_expires_and_reports_measured_duration(self):
        self.assertEqual(
            self.visible_rows(STATE="done", STARTED_AT=self.now - 850, FINISHED_AT=self.now - 10),
            "takeoff rename, source files · done in 14m",
        )
        self.assertEqual(self.run_statusline(STATE="done", FINISHED_AT=self.now - 610), self.first_row.encode("utf-8"))

    def test_description_is_printed_literally(self):
        second = self.visible_rows(DESC="$(touch pwned)", STEPS_DONE=0, STEPS_TOTAL=0)
        self.assertEqual(second, "$(touch pwned) · 8m elapsed")
        self.assertFalse((self.home / "pwned").exists())

    def test_waiting_without_eta_and_invalid_timestamps(self):
        second = self.visible_rows(STATE="waiting")
        self.assertEqual(second, "takeoff rename, source files · step 3/5 · 8m elapsed · waiting on background work")
        for key in ("STARTED_AT", "FINISHED_AT", "ETA_AT", "UPDATED_AT"):
            with self.subTest(key=key):
                self.assertEqual(self.run_statusline(**{key: "invalid"}), self.first_row.encode("utf-8"))


class PermissionDeniedLogTests(HookCase):
    def test_denial_is_logged_and_truncated(self):
        payload = {
            "tool_name": "Bash",
            "reason": "Blocked by classifier",
            "cwd": "C:/work",
            "tool_input": {"command": "x" * 700},
        }
        result = self.run_hook("permission_denied_log.py", payload)
        self.assertEqual(result.returncode, 0)
        path = self.home / ".claude" / "denials.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        value = json.loads(lines[0])
        self.assertEqual(len(value["tool_input"]["command"]), 500)
        self.assertIs(value["tool_input"]["truncated"], True)


class DraftWrapGuardTests(HookCase):
    wrapped = (
        "This paragraph has been split across several lines\n"
        "and its next line continues the same thought\n"
        "with a final line ending the paragraph."
    )

    def setUp(self):
        marker = self.home / ".claude" / "wrap-ok"
        if marker.is_file():
            marker.unlink()

    def run_draft(self, path="draft.md", tool="Write", **tool_input):
        tool_input["file_path"] = path
        return self.run_hook("draft_wrap_guard.py", {
            "tool_name": tool, "tool_input": tool_input,
        })

    def draft_file(self, content):
        path = self.home / self._testMethodName / "draft.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="")
        return path

    def test_edit_absent_old_string_is_allowed(self):
        path = self.draft_file("A clean paragraph.")
        result = self.run_draft(path=str(path), tool="Edit", old_string="absent", new_string=self.wrapped)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_replace_all_reports_both_inserted_paragraphs(self):
        path = self.draft_file("TOKEN\n\nTOKEN")
        result = self.run_draft(path=str(path), tool="Edit", old_string="TOKEN",
                                new_string=self.wrapped, replace_all=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("line 1 (", result.stderr)
        self.assertIn("and 1 more paragraphs", result.stderr)

    def test_edit_only_checks_first_occurrence_by_default(self):
        path = self.draft_file("```text\nTOKEN\n```\n\nTOKEN")
        result = self.run_draft(path=str(path), tool="Edit", old_string="TOKEN", new_string=self.wrapped)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_edit_ignores_existing_wrapped_paragraph(self):
        path = self.draft_file(self.wrapped + "\n\nTOKEN")
        result = self.run_draft(path=str(path), tool="Edit", old_string="TOKEN", new_string="Clean.")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_edit_empty_insertion_and_crlf_line_numbers(self):
        path = self.draft_file("First.\r\n\r\nTOKEN")
        result = self.run_draft(path=str(path), tool="Edit", old_string="TOKEN", new_string=self.wrapped)
        self.assertEqual(result.returncode, 2)
        self.assertIn("line 3 (", result.stderr)
        result = self.run_draft(path=str(path), tool="Edit", old_string="", new_string=self.wrapped + "\n\n")
        self.assertEqual(result.returncode, 2)
        self.assertIn("line 1 (", result.stderr)

    def test_edit_append_matches_lf_payload_on_both_line_endings(self):
        original = "First paragraph.\nSecond sentence.\n"
        path = self.draft_file("")
        for ending in ("\r\n", "\n"):
            with self.subTest(ending=ending):
                content = original.replace("\n", ending).encode("utf-8")
                path.write_bytes(content)
                result = self.run_draft(path=str(path), tool="Edit", old_string=original,
                                        new_string=original + "\n" + self.wrapped)
                self.assertEqual(result.returncode, 2)
                self.assertIn("hard-wrapped at line 4 (", result.stderr)
                self.assertEqual(path.read_bytes(), content)

    def test_multiedit_normalizes_old_and_new_strings(self):
        original = "First paragraph.\nSecond sentence.\n"
        path = self.draft_file(original)
        interim = original + "\nTOKEN"
        result = self.run_draft(path=str(path), tool="MultiEdit", edits=[
            {"old_string": original.replace("\n", "\r\n"),
             "new_string": interim.replace("\n", "\r\n")},
            {"old_string": interim, "new_string": original + "\n" + self.wrapped},
        ])
        self.assertEqual(result.returncode, 2)
        self.assertIn("edit 2, line 4 (", result.stderr)

    def test_absent_old_string_after_normalization_is_allowed(self):
        path = self.draft_file("")
        path.write_bytes(b"First paragraph.\r\nSecond sentence.\r\n")
        result = self.run_draft(path=str(path), tool="Edit",
                                old_string="Absent paragraph.\n", new_string=self.wrapped)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_multiedit_updates_prior_spans_when_lines_shift(self):
        path = self.draft_file("TITLE\n\nTOKEN")
        result = self.run_draft(path=str(path), tool="MultiEdit", edits=[
            {"old_string": "TOKEN", "new_string": self.wrapped},
            {"old_string": "TITLE", "new_string": "Title.\n\nAnother paragraph."},
        ])
        self.assertEqual(result.returncode, 2)
        self.assertIn("edit 1, line 5 (", result.stderr)

    def test_multiedit_can_remove_a_previous_finding(self):
        path = self.draft_file("TOKEN")
        result = self.run_draft(path=str(path), tool="MultiEdit", edits=[
            {"old_string": "TOKEN", "new_string": self.wrapped},
            {"old_string": self.wrapped, "new_string": "Clean."},
        ])
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_multiedit_missing_file_uses_first_edit_as_document(self):
        result = self.run_draft(tool="MultiEdit", edits=[
            {"old_string": "", "new_string": "TOKEN"},
            {"old_string": "TOKEN", "new_string": self.wrapped},
        ])
        self.assertEqual(result.returncode, 2)
        self.assertIn("edit 2, line 1 (", result.stderr)

    def test_unreadable_and_oversized_targets_are_allowed(self):
        path = self.draft_file("A" * (2 * 1024 * 1024))
        directory = path.parent / "unreadable.md"
        directory.mkdir()
        for target in (path, directory):
            with self.subTest(target=target):
                result = self.run_draft(path=str(target),
                                        tool="Edit", old_string="A", new_string=self.wrapped)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_wrapped_write_is_blocked(self):
        result = self.run_draft(content=self.wrapped)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, (
            "draft_wrap_guard: draft.md looks hard-wrapped at line 1 "
            f"({self.wrapped.splitlines()[0]}). Write each paragraph as one line; "
            "only commit bodies wrap at 72 columns."
            " To write wrapped text on purpose, put one line saying why into "
            "~/.claude/wrap-ok (valid 30 minutes).\n"
        ))

    def test_single_line_paragraphs_are_allowed(self):
        result = self.run_draft(content="One paragraph.\n\nAnother paragraph.")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_design_template_write_is_allowed(self):
        text = (REPO / "templates" / "DESIGN.md").read_text(encoding="utf-8")
        result = self.run_draft(path="DESIGN.md", content=text)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_design_tokens_allow_fences_but_block_body_prose(self):
        text = "-" * 3 + '\nname: "Sample country indicators"\nversion: 1\n'
        text += "\n" * 60 + "-" * 3 + "\n# Sample design\n```yaml\n"
        text += "scale: [4, 8, 12, 16, 20, 24, 32, 40, 44, 48, 56, 64, 96]\nradius: 4\n```\n"
        result = self.run_draft(path="DESIGN.md", content=text)
        self.assertEqual(result.returncode, 0, result.stderr)
        for separator in ("", "~~~yaml\n" + self.wrapped + "\n~~~\n"):
            with self.subTest(separator=separator):
                content = text + separator + self.wrapped
                result = self.run_draft(path="DESIGN.md", content=content)
                self.assertEqual(result.returncode, 2, result.stderr)
                line_number = len((text + separator).splitlines()) + 1
                self.assertIn(f"hard-wrapped at line {line_number} (", result.stderr)

    def test_python_write_is_allowed(self):
        result = self.run_draft(path="draft.py", content="# " + self.wrapped)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_wrapped_edit_is_blocked(self):
        path = self.draft_file("First paragraph.")
        result = self.run_draft(path=str(path), tool="Edit", old_string="First paragraph.",
                                new_string="First paragraph.\n\n" + self.wrapped)
        self.assertEqual(result.returncode, 2)
        self.assertIn("hard-wrapped at line 3 (", result.stderr)
        self.assertEqual(path.read_text(encoding="utf-8"), "First paragraph.")

    def test_wrapped_multiedit_is_blocked(self):
        path = self.draft_file("First.\n\nTOKEN")
        result = self.run_draft(path=str(path), tool="MultiEdit", edits=[
            {"old_string": "First.", "new_string": "A clean paragraph."},
            {"old_string": "TOKEN", "new_string": self.wrapped},
        ])
        self.assertEqual(result.returncode, 2)
        self.assertIn("hard-wrapped at edit 2, line 3 (", result.stderr)

    def test_multiedit_keeps_edits_separate(self):
        path = self.draft_file("FIRST\n\nSECOND")
        result = self.run_draft(path=str(path), tool="MultiEdit", edits=[
            {"old_string": "FIRST", "new_string": self.wrapped.splitlines()[0]},
            {"old_string": "SECOND", "new_string": "and a separate edit"},
        ])
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_commit_message_is_allowed(self):
        result = self.run_draft(path="COMMIT_EDITMSG", content=self.wrapped)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_exempt_paths_are_allowed(self):
        for path in (
            "repo/.git/draft.md", "COMMIT_EDITMSG.md", "MERGE_MSG.txt",
            "CHANGELOG.md", "node_modules/draft.md", ".venv/draft.txt",
            "C:\\repo\\.git\\draft.md", "repo/node_modules/draft.md",
        ):
            with self.subTest(path=path):
                result = self.run_draft(path=path, content=self.wrapped)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_uppercase_suffix_is_blocked(self):
        result = self.run_draft(path="draft.TXT", content=self.wrapped)
        self.assertEqual(result.returncode, 2)

    def test_more_paragraphs_are_counted(self):
        result = self.run_draft(content=self.wrapped + "\n\n" + self.wrapped)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr.splitlines()[1], "draft_wrap_guard: and 1 more paragraphs")

    def test_malformed_payload_is_allowed(self):
        for raw in ("", "not json", "[]", '{"tool_name": [], "tool_input": {}}'):
            with self.subTest(raw=raw):
                result = self.run_hook("draft_wrap_guard.py", raw=raw)
                self.assertEqual(result.returncode, 0, result.stderr)
        for tool_input in (None, {}, {"file_path": []}, {"file_path": "draft.md", "content": []}):
            with self.subTest(tool_input=tool_input):
                result = self.run_hook("draft_wrap_guard.py", {
                    "tool_name": "Write", "tool_input": tool_input,
                })
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_malformed_multiedit_is_allowed(self):
        for edits in (None, {}, [None], [{"new_string": self.wrapped}, {"new_string": []}]):
            with self.subTest(edits=edits):
                result = self.run_draft(tool="MultiEdit", edits=edits)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_unrelated_tool_is_allowed(self):
        result = self.run_draft(tool="NotebookEdit", content=self.wrapped)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_file_edit_behaves_like_write(self):
        result = self.run_draft(tool="Edit", new_string=self.wrapped)
        self.assertEqual(result.returncode, 2)
        self.assertIn("hard-wrapped at line 1 (", result.stderr)

    def test_edit_inside_fence_is_allowed(self):
        old = "python tools/runner.py execute requested task\nand read the generated task output"
        new = old + "\nwith additional command arguments here"
        path = self.draft_file("```sh\n" + old + "\n```\n")
        result = self.run_draft(path=str(path), tool="Edit", old_string=old, new_string=new)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_edit_preserves_known_fence_context(self):
        result = self.run_draft(tool="Edit", new_string="```text\n\n" + self.wrapped + "\n```")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_edit_indented_continuation_is_allowed(self):
        path = self.draft_file("- List item\n  TOKEN")
        new = "\n".join("  " + line for line in self.wrapped.splitlines())
        result = self.run_draft(path=str(path), tool="Edit", old_string="  TOKEN", new_string=new)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_multiedit_preserves_fence_context(self):
        path = self.draft_file("```text\nFIRST\n\nSECOND\n```")
        result = self.run_draft(path=str(path), tool="MultiEdit", edits=[
            {"old_string": "FIRST", "new_string": self.wrapped},
            {"old_string": "SECOND", "new_string": self.wrapped},
        ])
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_multiedit_counts_across_edits(self):
        path = self.draft_file("FIRST\n\nSECOND")
        result = self.run_draft(path=str(path), tool="MultiEdit", edits=[
            {"old_string": "FIRST", "new_string": self.wrapped},
            {"old_string": "SECOND", "new_string": self.wrapped},
        ])
        self.assertEqual(result.returncode, 2)
        self.assertIn("edit 1, line 1 (", result.stderr)
        self.assertIn("and 1 more paragraphs", result.stderr)

    def test_fresh_marker_allows_wrapped_text(self):
        marker = self.home / ".claude" / "wrap-ok"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("Preserve intentional line breaks.\n", encoding="utf-8")
        result = self.run_draft(content=self.wrapped)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_fresh_marker_with_utf8_bom_allows_and_logs(self):
        marker = self.home / ".claude" / "wrap-ok"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_bytes(b"\xef\xbb\xbftrivial: one line")
        log = self.home / ".claude" / "wrap-ok-log.jsonl"
        before = log.read_text(encoding="utf-8").splitlines() if log.is_file() else []
        result = self.run_draft(content=self.wrapped)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), len(before) + 1)
        self.assertEqual(json.loads(lines[-1])["marker"], "trivial: one line")

    def test_fresh_marker_without_utf8_bom_allows_and_logs(self):
        marker = self.home / ".claude" / "wrap-ok"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_bytes(b"trivial: one line")
        log = self.home / ".claude" / "wrap-ok-log.jsonl"
        before = log.read_text(encoding="utf-8").splitlines() if log.is_file() else []
        result = self.run_draft(content=self.wrapped)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), len(before) + 1)
        self.assertEqual(json.loads(lines[-1])["marker"], "trivial: one line")

    def test_stale_marker_blocks_wrapped_text(self):
        marker = self.home / ".claude" / "wrap-ok"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("Preserve intentional line breaks.\n", encoding="utf-8")
        old = time.time() - 31 * 60
        os.utime(marker, (old, old))
        result = self.run_draft(content=self.wrapped)
        self.assertEqual(result.returncode, 2)

    def test_scratch_commit_files_are_allowed(self):
        for path in ("commit-msg.txt", "COMMIT-body.md", "merge_msg.txt", "merge-msg.md"):
            with self.subTest(path=path):
                result = self.run_draft(path=path, content=self.wrapped)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_commitment_and_embedded_commit_are_checked(self):
        for path in ("commitment-post.md", "draft-commit-body.md", "CUSTOM_MSG.txt"):
            with self.subTest(path=path):
                result = self.run_draft(path=path, content=self.wrapped)
                self.assertEqual(result.returncode, 2)

    def test_capitalized_new_thought_is_allowed(self):
        result = self.run_draft(content="Next steps for the collector rollout\nA second paragraph starts a new thought.\n")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_two_line_command_edit_is_allowed_inside_fence(self):
        command = "python tools/pr_review_runner.py --base main --json\nand read pr-review-findings.json"
        path = self.draft_file("```sh\nTOKEN\n```")
        result = self.run_draft(path=str(path), tool="Edit", old_string="TOKEN", new_string=command)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_fresh_marker_appends_audit_record(self):
        marker = self.home / ".claude" / "wrap-ok"
        marker.parent.mkdir(parents=True, exist_ok=True)
        reason = "Preserve intentional wrapping.\n" + "Context " * 40
        marker.write_text(reason, encoding="utf-8")
        log = self.home / ".claude" / "wrap-ok-log.jsonl"
        before = log.read_text(encoding="utf-8").splitlines() if log.is_file() else []
        result = self.run_draft(content=self.wrapped)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), len(before) + 1)
        record = json.loads(lines[-1])
        self.assertEqual(set(record), {"ts", "path", "marker", "cwd", "guard", "findings"})
        self.assertTrue(record["ts"])
        self.assertEqual(record["path"], "draft.md")
        self.assertEqual(record["marker"], reason.strip()[:200])
        self.assertIsNone(record["cwd"])
        self.assertEqual(record["guard"], "draft_wrap_guard")
        self.assertEqual(record["findings"], 1)
        result = self.run_draft(content="A clean paragraph.")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(log.read_text(encoding="utf-8").splitlines(), lines)
        self.assertFalse((self.home / ".claude" / "direct-edit-log.jsonl").exists())

    def test_write_headings_separate_paragraphs(self):
        result = self.run_draft(content="\n".join("## Heading\n" + self.wrapped for _ in range(3)))
        self.assertEqual(result.returncode, 2)
        self.assertIn("hard-wrapped at line 2 (", result.stderr)
        self.assertIn("and 2 more paragraphs", result.stderr)


class InstallerTests(unittest.TestCase):
    @contextlib.contextmanager
    def conditional_markdown_fixture(self, text):
        with tempfile.TemporaryDirectory(dir=self.base) as temporary:
            with mock.patch.object(self, "base", Path(temporary)):
                copied = self.copy_repo_without_local_machine_files("fixturepack")
                (copied / "claude" / "CLAUDE.md").write_bytes(text.encode("utf-8"))
                home = self.new_home("fixturesecond")
                yield home, copied

    def test_conditional_markdown_markers_removed_and_local_override(self):
        text = "# Shared\n<!-- harness:if codex_first -->\nfixtureskill\n<!-- harness:else -->\nfixturetool\n<!-- harness:end -->\n"
        with self.conditional_markdown_fixture(text) as (home, copied):
            local = copied / "machines" / f"{TEST_MACHINE}.local.json"
            destination = home / ".claude" / "CLAUDE.md"
            for enabled, expected in ((True, "fixtureskill"), (False, "fixturetool")):
                with self.subTest(codex_first=enabled):
                    local.write_text(json.dumps({"codex_first": enabled}), encoding="utf-8")
                    result = self.run_install(home, copied)
                    self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                    self.assertEqual(destination.read_bytes(), f"# Shared\n{expected}\n".encode("utf-8"))
                    self.assertNotIn("<!-- harness:", destination.read_text(encoding="utf-8"))
            repeated = self.run_install(home, copied)
            self.assertEqual(repeated.returncode, 0, repeated.stderr or repeated.stdout)
            self.assertIn(f"ACTION  {destination}  (unchanged)", repeated.stdout)

    def test_conditional_markdown_skill_and_negation(self):
        text = "<!-- harness:if skill:fixtureskill -->\nfixtureskill\n<!-- harness:end -->\n<!-- harness:if !skill:fixtureskill -->\nfixturesecond\n<!-- harness:end -->\n"
        with self.conditional_markdown_fixture(text) as (home, copied):
            skill = copied / "claude" / "skills" / "fixtureskill"
            self.assertFalse(skill.exists())
            for present, expected in ((False, b"fixturesecond\n"), (True, b"fixtureskill\n")):
                with self.subTest(present=present):
                    if present:
                        skill.mkdir()
                    result = self.run_install(home, copied)
                    self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                    self.assertEqual((home / ".claude" / "CLAUDE.md").read_bytes(), expected)

    def test_conditional_markdown_pack_skill_and_negation(self):
        text = "<!-- harness:if skill:fixtureskill -->\nfixtureskill\n<!-- harness:end -->\n<!-- harness:if !skill:fixtureskill -->\nfixturesecond\n<!-- harness:end -->\n"
        with self.gh_credentials_fixture() as (module, installer, home):
            skill = home / "claude" / "packs" / "fixturepack" / "skills" / "fixtureskill"
            skill.mkdir(parents=True)
            for machine, expected in (
                ({"packs": ["fixturepack"]}, "fixtureskill\n"),
                ({}, "fixturesecond\n"),
                ({"packs": []}, "fixturesecond\n"),
                ({"packs": ["fixturesecond"]}, "fixturesecond\n"),
                ({"packs": None}, "fixturesecond\n"),
                ({"packs": "fixturepack"}, "fixturesecond\n"),
                ({"packs": {}}, "fixturesecond\n"),
            ):
                with self.subTest(machine=machine):
                    self.assertEqual(module.render_conditional_markdown(text, machine, home), expected)

    def test_conditional_markdown_client_reviewers(self):
        text = "".join(
            f"<!-- harness:if reviewer:{name} -->\n{name}\n<!-- harness:end -->\n"
            f"<!-- harness:if !reviewer:{name} -->\nfixtureskill\n<!-- harness:end -->\n"
            for name in ("muse", "kimi", "fixturetool")
        )
        with self.gh_credentials_fixture() as (module, installer, home):
            for configured in (None, [{"name": name} for name in ("muse", "kimi", "fixturetool")]):
                for client in (False, True):
                    with self.subTest(configured=configured, client=client):
                        machine = {"client": client, "pr_review_reviewers": configured}
                        expected = "fixtureskill\nfixtureskill\nfixturetool\n" if client else "muse\nkimi\nfixturetool\n"
                        self.assertEqual(module.render_conditional_markdown(text, machine, home), expected)

    def test_conditional_markdown_reviewer_and_negation(self):
        text = "<!-- harness:if reviewer:fixturetool -->\nfixturetool\n<!-- harness:end -->\n<!-- harness:if !reviewer:fixturetool -->\nfixturesecond\n<!-- harness:end -->\n"
        with self.gh_credentials_fixture() as (module, installer, home):
            for machine, expected in (
                ({}, "fixturetool\n"),
                ({"pr_review_reviewers": [{"name": "fixturetool", "cmd": "fixturetool", "stdin": True}]}, "fixturetool\n"),
                ({"pr_review_reviewers": [{"name": "fixturesecond", "cmd": "fixturesecond", "stdin": True}]}, "fixturesecond\n"),
                ({"pr_review_reviewers": []}, "fixturetool\n"),
                ({"pr_review_reviewers": None}, "fixturetool\n"),
                ({"pr_review_reviewers": {}}, "fixturetool\n"),
                ({"pr_review_reviewers": "fixturetool"}, "fixturetool\n"),
                ({"pr_review_reviewers": 1}, "fixturetool\n"),
                ({"pr_review_reviewers": ["fixturetool"]}, "fixturesecond\n"),
            ):
                with self.subTest(machine=machine):
                    self.assertEqual(module.render_conditional_markdown(text, machine, home), expected)

    def test_conditional_markdown_refusals_before_writes(self):
        cases = (
            ("<!-- harness:if fixturetool -->\n<!-- harness:end -->\n", 2, "<!-- harness:if fixturetool -->"),
            ("<!-- harness:end -->\n", 2, "<!-- harness:end -->"),
            ("<!-- harness:if codex_first -->\nfixtureskill\n", 2, "<!-- harness:if codex_first -->"),
            ("<!-- harness:if codex_first -->\n<!-- harness:else -->\n<!-- harness:else -->\n<!-- harness:end -->\n", 4, "<!-- harness:else -->"),
            ("<!-- harness:if codex_first -->\n<!-- harness:if harvest -->\n<!-- harness:end -->\n", 3, "<!-- harness:if harvest -->"),
            ("<!-- harness:else -->\n", 2, "<!-- harness:else -->"),
            ("<!-- harness:if codex_first and harvest -->\n<!-- harness:end -->\n", 2, "<!-- harness:if codex_first and harvest -->"),
            ("<!-- harness:unknown -->\n", 2, "<!-- harness:unknown -->"),
        )
        for text, line_number, marker in cases:
            with self.subTest(text=text):
                with self.conditional_markdown_fixture("# Shared\n" + text) as (home, copied):
                    result = self.run_install(home, copied)
                    self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                    self.assertIn(f"install refused: line {line_number}: {marker}", result.stdout)
                    self.assertEqual(list(home.iterdir()), [])

    def test_conditional_markdown_dry_run(self):
        text = "<!-- harness:if codex_first -->\nfixtureskill\n<!-- harness:else -->\nfixturetool\n<!-- harness:end -->\n"
        with self.conditional_markdown_fixture(text) as (home, copied):
            result = self.run_install(home, copied, ["--dry-run"])
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            self.assertIn(f"ACTION  {home / '.claude' / 'CLAUDE.md'}  (would write)", result.stdout)
            self.assertEqual(list(home.iterdir()), [])

    def test_conditional_markdown_without_markers_byte_identical(self):
        text = "# Shared\n\n  fixtureskill  \n\nfixturetool\n"
        with self.conditional_markdown_fixture(text) as (home, copied):
            result = self.run_install(home, copied)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            self.assertEqual((home / ".claude" / "CLAUDE.md").read_bytes(), text.encode("utf-8"))

    def test_conditional_markdown_real_shared_file(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            source = REPO / "claude" / "CLAUDE.md"
            raw = source.read_text(encoding="utf-8")

            def expected_markdown(repo, machine):
                expected = []
                keep = True
                for line in raw.splitlines(keepends=True):
                    marker = line.strip()
                    if marker.startswith("<!-- harness:if "):
                        condition = marker.removeprefix("<!-- harness:if ").removesuffix(" -->")
                        if condition == "codex_first":
                            keep = machine[condition]
                        elif condition == "progress_line":
                            keep = machine.get(condition, True)
                        elif condition.startswith("skill:"):
                            keep = (repo / "claude" / "skills" / condition.split(":", 1)[1]).is_dir()
                        else:
                            self.assertTrue(condition.startswith("reviewer:"), condition)
                            keep = True
                    elif marker == "<!-- harness:else -->":
                        keep = not keep
                    elif marker == "<!-- harness:end -->":
                        keep = True
                    elif keep:
                        expected.append(line)
                return "".join(expected)

            machine = {"codex_first": True}
            expected = expected_markdown(REPO, machine)
            rendered = module.render_conditional_markdown(raw, machine, REPO)
            self.assertEqual(rendered, expected)
            self.assertNotIn("<!-- harness:", rendered)
            self.assertLessEqual(len(rendered.splitlines()), 80)
            self.assertNotIn(b"\r", source.read_bytes())
            alternative_machine = {"codex_first": False, "progress_line": False}
            alternative = module.render_conditional_markdown(raw, alternative_machine, REPO)
            self.assertEqual(alternative, expected_markdown(REPO, alternative_machine))
            self.assertLessEqual(len(alternative.splitlines()), 80)
            self.assertIn("Delegating to a Sonnet agent", alternative)
            self.assertNotIn("codex exec", alternative)
            with self.subTest(repo="fixturepack"):
                copied = self.copy_repo_without_local_machine_files("fixturepack")
                remote = copied / "claude" / "skills" / "remote"
                self.assertTrue(remote.resolve().is_relative_to(self.base.resolve()))
                if remote.is_dir():
                    shutil.rmtree(remote)
                self.assertFalse(remote.exists())
                rendered = module.render_conditional_markdown(raw, machine, copied)
                self.assertEqual(rendered, expected_markdown(copied, machine))
                self.assertNotIn("Remote prompts", rendered)
                self.assertIn("Muse Wonder Full", rendered)

    def test_conditional_markdown_boolean_defaults_and_negation(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            defaults = {"codex_first": True, "harvest": True, "design": True, "plan_tools": True, "publish": False, "statusline": True, "progress_line": True, "client": False}
            for key, default in defaults.items():
                text = f"<!-- harness:if {key} -->\nfixtureskill\n<!-- harness:else -->\nfixturesecond\n<!-- harness:end -->\n"
                negated = text.replace(f"if {key}", f"if !{key}")
                for machine, enabled in (({}, default), ({key: True}, True), ({key: False}, False)):
                    with self.subTest(key=key, machine=machine):
                        self.assertEqual(module.render_conditional_markdown(text, machine, home), "fixtureskill\n" if enabled else "fixturesecond\n")
                        self.assertEqual(module.render_conditional_markdown(negated, machine, home), "fixturesecond\n" if enabled else "fixtureskill\n")
            text = "<!-- harness:if fixturetool -->\nfixtureskill\n<!-- harness:end -->\n"
            self.assertEqual(module.render_conditional_markdown(text, {"fixturetool": True}, home), "fixtureskill\n")

    def test_conditional_markdown_non_boolean_named_key_refused(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            for key in ("codex_first", "fixturetool"):
                for value in (None, 0, 1, "true", [], {}):
                    with self.subTest(key=key, value=value):
                        marker = f"<!-- harness:if {key} -->"
                        with self.assertRaisesRegex(ValueError, f"line 1: {marker}: {key} must be true or false"):
                            module.render_conditional_markdown(marker + "\n<!-- harness:end -->\n", {key: value}, home)

    def test_conditional_markdown_preserves_whitespace_and_physical_lines(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            text = "# Shared\n\n \t<!-- harness:if codex_first --> \t\n  fixtureskill  \n\n \t<!-- harness:else --> \t\nfixturesecond\n \t<!-- harness:end --> \t\nfixturetool\n"
            expected = "# Shared\n\n  fixtureskill  \n\nfixturetool\n"
            self.assertEqual(module.render_conditional_markdown(text, {}, home), expected)
            self.assertEqual(module.render_conditional_markdown("fixtureskill", {}, home), "fixtureskill")
            for separator in ("\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"):
                with self.subTest(separator=separator):
                    content = f"fixtureskill{separator}fixturetool\nfixturesecond\n"
                    self.assertEqual(module.render_conditional_markdown(content, {}, home).encode("utf-8"), content.encode("utf-8"))
                    with self.assertRaisesRegex(ValueError, "line 3: <!-- harness:end -->"):
                        module.render_conditional_markdown(content + "<!-- harness:end -->\n", {}, home)

    def test_conditional_markdown_fenced_markers_are_content(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            for fence, other_fence in (("```", "~~~"), ("~~~", "```")):
                content = f"  {fence}text\n<!-- harness:if fixturetool -->\nfixturetool <!-- harness:end -->\n{other_fence}\n<!-- harness:else -->\n<!-- harness:end -->\n{fence}\n"
                text = f"<!-- harness:if codex_first -->\n{content}fixtureskill\n<!-- harness:else -->\nfixturesecond\n<!-- harness:end -->\n"
                for enabled in (True, False):
                    with self.subTest(fence=fence, codex_first=enabled):
                        expected = content + "fixtureskill\n" if enabled else "fixturesecond\n"
                        self.assertEqual(module.render_conditional_markdown(text, {"codex_first": enabled}, home), expected)
                with self.subTest(fence=fence):
                    self.assertEqual(module.render_conditional_markdown(content, {}, home), content)

    def test_conditional_markdown_stray_markers_refused_before_writes(self):
        for marker in (
            "fixturetool <!-- harness:if codex_first -->",
            "<!-- harness:if codex_first --> fixturetool",
            "<!-- harness:end --> fixturetool",
            "<!-- harness:else --> fixturetool",
            "<!-- harness:unknown -->",
        ):
            with self.subTest(marker=marker):
                with self.conditional_markdown_fixture(f"# Shared\n{marker}\n") as (home, copied):
                    result = self.run_install(home, copied)
                    self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                    self.assertIn(f"install refused: line 2: {marker}: marker must be alone on its line", result.stdout)
                    self.assertEqual(list(home.iterdir()), [])

    def test_conditional_markdown_install_preserves_crlf(self):
        text = "# Shared\r\n<!-- harness:if codex_first -->\r\nfixtureskill\r\n<!-- harness:end -->\r\n"
        with self.conditional_markdown_fixture(text) as (home, copied):
            local = copied / "machines" / f"{TEST_MACHINE}.local.json"
            local.write_text(json.dumps({"codex_first": True}), encoding="utf-8")
            result = self.run_install(home, copied)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            self.assertEqual((home / ".claude" / "CLAUDE.md").read_bytes(), b"# Shared\r\nfixtureskill\r\n")

    def test_conditional_markdown_install_drops_bom_only(self):
        text = "# Shared\r\nfixtureskill\r\nfixturetool"
        with self.conditional_markdown_fixture("\ufeff" + text) as (home, copied):
            result = self.run_install(home, copied)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            self.assertEqual((home / ".claude" / "CLAUDE.md").read_bytes(), text.encode("utf-8"))

    @contextlib.contextmanager
    def gh_credentials_fixture(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory(prefix=TEST_TEMP_PREFIX) as temporary:
            home = Path(temporary).resolve() / "home with spaces"
            home.mkdir()
            yield module, module.Installer(home, REPO, False), home

    def gh_config(self, home, key, cwd=None):
        environment = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(home / ".gitconfig"), HOME=str(home))
        return subprocess.run(["git", "config", "--get-all", key], cwd=cwd or home, env=environment, capture_output=True, text=True, timeout=scaled(10))

    def test_installed_commands_preserve_interpreter_symlink(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            link = home / "python"
            try:
                link.symlink_to(sys.executable)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlink creation unavailable: {exc}")

            machine = {"gh_account": "personal"}
            (home / ".git").mkdir()
            options = {"git_hooks": home, "home": home, "dry_run": False, "gitleaks": None}

            def install(executable, settings):
                with mock.patch.object(sys, "executable", str(executable)):
                    settings = module.merge_settings(settings, machine, home)
                    module.install_gh_credentials(installer, machine)
                    with mock.patch.object(shutil, "which", return_value=None):
                        module.install_git_hooks(options)
                return settings, (home / ".gitconfig").read_bytes(), (home / ".git/hooks/commit-msg").read_bytes()

            fresh = install(link, {})
            commands = [
                hook["command"]
                for entries in fresh[0]["hooks"].values()
                for entry in entries
                for hook in entry["hooks"]
            ]
            self.assertTrue(commands)
            for command in commands:
                self.assertTrue(command.startswith(f'"{link.as_posix()}" '), command)
            for host in ("github.com", "gist.github.com"):
                helpers = self.gh_config(home, f"credential.https://{host}.helper")
                self.assertEqual(helpers.returncode, 0, helpers.stderr)
                self.assertEqual(helpers.stdout.splitlines()[1], f'!"{link.as_posix()}" -I "{home.as_posix()}/.claude/hooks/gh_credential_helper.py"')
            self.assertIn(f'exec "{link.as_posix()}" '.encode(), fresh[2])

            previous, _, _ = install(link.resolve(), {})
            self.assertEqual(install(link, previous), fresh)

    def test_gh_credentials_block_and_fragments(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            machine = {"gh_accounts": {"~/projects/nested": "nested", "default": "personal", "~/projects": "work"}}
            module.install_gh_credentials(installer, machine)
            config = (home / ".gitconfig").read_text()
            self.assertIn('# harness gh accounts begin\n', config)
            self.assertIn('# harness gh accounts end\n', config)
            self.assertLess(config.index("gitconfig-gh-projects\""), config.index("gitconfig-gh-projects-nested\""))
            for host in ("github.com", "gist.github.com"):
                helpers = self.gh_config(home, f"credential.https://{host}.helper")
                self.assertEqual(helpers.returncode, 0, helpers.stderr)
                interpreter = os.path.abspath(sys.executable).replace("\\", "/")
                self.assertEqual(helpers.stdout.splitlines(), ["", f'!"{interpreter}" -I "{home.as_posix()}/.claude/hooks/gh_credential_helper.py"', '!gh auth git-credential'])
                for folder, expected in (("elsewhere", "personal"), ("projects/repo", "work"), ("projects/nested/repo", "nested")):
                    repo = home / folder
                    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
                    result = self.gh_config(home, f"credential.https://{host}.username", repo)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines()[-1], expected)
            for slug, login in (("projects", "work"), ("projects-nested", "nested")):
                fragment = home / ".claude/local" / ("gitconfig-gh-" + slug)
                self.assertEqual(fragment.read_text(), f'[credential "https://github.com"]\n\tusername = "{login}"\n[credential "https://gist.github.com"]\n\tusername = "{login}"\n')

    def test_gh_credentials_idempotent_and_backed_up(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            config = home / ".gitconfig"
            original = b"[user]\r\n\tname = Example\r\n"
            config.write_bytes(original)
            machine = {"gh_accounts": {"default": "personal", "~/projects": "work"}}
            module.install_gh_credentials(installer, machine)
            first = config.read_bytes()
            self.assertTrue(first.startswith(original))
            self.assertNotIn(b"\n", first.replace(b"\r\n", b""))
            self.assertEqual((installer.backup_root / ".gitconfig").read_bytes(), original)
            module.install_gh_credentials(module.Installer(home, REPO, False), machine)
            self.assertEqual(config.read_bytes(), first)
            self.assertEqual(len(list((home / ".claude/local").glob("backup-*"))), 1)

    def test_gh_credentials_replace_block_in_place(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            prefix = b"# untouched prefix\r\n[user]\r\n\tname = Example\r\n"
            suffix = b"[alias]\r\n\ts = status\r\n# untouched suffix"
            config = home / ".gitconfig"
            config.write_bytes(prefix + b"# harness gh accounts begin\r\n# old block\r\n# harness gh accounts end\r\n" + suffix)
            module.install_gh_credentials(installer, {"gh_accounts": {"default": "new"}})
            result = config.read_bytes()
            self.assertTrue(result.startswith(prefix))
            self.assertTrue(result.endswith(suffix))
            self.assertNotIn(b"# old block", result)
            self.assertEqual(result.count(b"# harness gh accounts begin"), 1)

    def test_gh_credentials_reset_and_reuse_existing_helper(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            original = b'[credential "https://github.com"]\n\thelper = !gh auth git-credential\n[credential "https://gist.github.com"]\n\thelper = !gh auth git-credential\n'
            config = home / ".gitconfig"
            config.write_bytes(original)
            module.install_gh_credentials(installer, {"gh_account": "personal"})
            result = config.read_bytes()
            self.assertTrue(result.startswith(original))
            self.assertEqual(result.count(b"!gh auth git-credential"), 4)
            self.assertIn(b'https://github.com"]\n\thelper =\n', result)
            self.assertEqual(self.gh_config(home, "credential.https://github.com.username").stdout.strip(), "personal")

    def test_gh_credentials_remove_block_and_fragments(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            config = home / ".gitconfig"
            original = b"# user content\n"
            config.write_bytes(original)
            module.install_gh_credentials(installer, {"gh_accounts": {"default": "personal", "~/projects": "work"}})
            module.install_gh_credentials(installer, {})
            self.assertEqual(config.read_bytes(), original)
            self.assertEqual(list((home / ".claude/local").glob("gitconfig-gh-*")), [])

    def test_gh_credentials_dry_run_writes_nothing(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            installer.dry_run = True
            with contextlib.redirect_stdout(io.StringIO()) as output:
                module.install_gh_credentials(installer, {"gh_accounts": {"default": "personal", "~/projects": "work"}})
            self.assertIn("would write", output.getvalue())
            self.assertEqual(list(home.iterdir()), [])

    def test_gh_credentials_reuse_quoted_and_bare_helpers(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            windows_line = r"    helper = !'C:\\Program Files\\GitHub CLI\\gh.exe' auth git-credential"
            bare_line = "\thelper = !'/opt/GitHub CLI/gh' auth git-credential"
            original = ('[credential]\n' + bare_line + '\n[credential "https://github.com"]\n' + windows_line + '\n').encode()
            config = home / ".gitconfig"
            config.write_bytes(original)
            module.install_gh_credentials(installer, {"gh_account": "personal"})
            first = config.read_bytes()
            self.assertTrue(first.startswith(original))
            block = first[len(original):].decode()
            self.assertEqual(block.count(windows_line), 1)
            self.assertEqual(block.count(bare_line), 1)
            self.assertLess(block.index(windows_line), block.index('[credential "https://gist.github.com"]'))
            self.assertIn("# The installer rewrites this block on every run; re-run install.py after a Python upgrade.", block)
            module.install_gh_credentials(installer, {"gh_account": "personal"})
            self.assertEqual(config.read_bytes(), first)

    def test_gh_credentials_placeholders_preserve_configuration(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            config = home / ".gitconfig"
            config.write_bytes(b"# keep this content\n")
            module.install_gh_credentials(installer, {"gh_accounts": {"default": "valid", "~/projects": "work"}})
            original = {path: path.read_bytes() for path in home.rglob("*") if path.is_file()}
            for invalid in ("TODO", "TODO-sample-handle", "ToDo", "bad_name", "bad login", "-start", "end-", "a" * 40):
                for machine in (
                    {"gh_accounts": {"default": invalid}},
                    {"gh_account": invalid},
                    {"gh_accounts": {"~/projects": "valid"}, "gh_account": invalid},
                    {"gh_accounts": {"default": "valid", "~/projects": invalid}},
                ):
                    with self.subTest(machine=machine), contextlib.redirect_stdout(io.StringIO()) as output:
                        module.validate_gh_accounts(machine, lambda key: "probe.json")
                        module.install_gh_credentials(installer, machine)
                        self.assertIn(f"skipped (gh account {invalid} is a placeholder)", output.getvalue())
                        self.assertEqual({path: path.read_bytes() for path in home.rglob("*") if path.is_file()}, original)

    def test_gh_credentials_default_fallback_and_agreement(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            for accounts in ({"~/projects": "work"}, {"default": "personal", "~/projects": "work"}):
                machine = {"gh_accounts": accounts, "gh_account": "personal"}
                module.validate_gh_accounts(machine, lambda key: "probe.json")
                module.install_gh_credentials(installer, machine)
                self.assertEqual(self.gh_config(home, "credential.https://github.com.username").stdout.strip(), "personal")
                self.assertEqual(machine["gh_accounts"], accounts)
            with self.assertRaisesRegex(ValueError, "gh_accounts.default.*gh_account"):
                module.validate_gh_accounts({"gh_accounts": {"default": "personal"}, "gh_account": "other"}, lambda key: "probe.json")

    def test_gh_credentials_removal_requires_absent_or_null_keys(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            config = home / ".gitconfig"
            original = b"# preserved\n"
            config.write_bytes(original)
            for machine in ({}, {"gh_accounts": None}, {"gh_account": None}, {"gh_accounts": None, "gh_account": None}):
                module.install_gh_credentials(installer, {"gh_accounts": {"default": "personal", "~/projects": "work"}})
                installed = config.read_bytes()
                fragments = {path: path.read_bytes() for path in (home / ".claude/local").glob("gitconfig-gh-*")}
                module.install_gh_credentials(installer, {"gh_accounts": {}})
                self.assertEqual(config.read_bytes(), installed)
                self.assertEqual({path: path.read_bytes() for path in fragments}, fragments)
                module.install_gh_credentials(installer, machine)
                self.assertEqual(config.read_bytes(), original)
                self.assertEqual(list((home / ".claude/local").glob("gitconfig-gh-*")), [])
            module.install_gh_credentials(installer, {"gh_accounts": None, "gh_account": "personal"})
            self.assertEqual(self.gh_config(home, "credential.https://github.com.username").stdout.strip(), "personal")

    def test_gh_credentials_valid_login_boundaries(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            for login in ("a", "9", "a-b", "a" * 39):
                with self.subTest(login=login), contextlib.redirect_stdout(io.StringIO()) as output:
                    module.install_gh_credentials(installer, {"gh_account": login})
                    self.assertNotIn("skipped", output.getvalue())
                    self.assertEqual(self.gh_config(home, "credential.https://github.com.username").stdout.strip(), login)

    def test_gh_accounts_reject_relative_prefixes(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            for prefix in ("relative", "./repo", "C:relative", "~alex/work", "~other"):
                with self.subTest(prefix=prefix), self.assertRaisesRegex(ValueError, re.escape(prefix)):
                    module.validate_gh_accounts({"gh_accounts": {prefix: "valid"}}, lambda key: "probe.json")
            for prefix in ("default", "~/repo", "~", "/srv/repo", "C:/repo", "C:\\repo"):
                module.validate_gh_accounts({"gh_accounts": {prefix: "valid"}}, lambda key: "probe.json")

    def test_install_with_placeholder_gh_login_completes(self):
        home = self.new_home("placeholder-gh-home")
        copied = self.copy_repo_without_local_machine_files("placeholder-gh-repo")
        local = home / ".claude/local/machine.local.json"
        local.parent.mkdir(parents=True)
        local.write_text(json.dumps({"gh_account": "TODO"}), encoding="utf-8")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("skipped (gh account TODO is a placeholder)", result.stdout)
        self.assertFalse((home / ".gitconfig").exists())

    def test_gh_accounts_validation(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for value in ([], "login", {"": "login"}, {"default": 123}, {"default": ""}, {"~/repo": None}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "gh_accounts"):
                module.validate_gh_accounts({"gh_accounts": value}, lambda key: "probe.json")
        for value in (123, "", " "):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "gh_account"):
                module.validate_gh_accounts({"gh_account": value}, lambda key: "probe.json")
        module.validate_gh_accounts({}, lambda key: "probe.json")
        module.validate_gh_accounts({"gh_accounts": {"default": "login", "~/repo": "other"}}, lambda key: "probe.json")

    def test_remote_skill_headless_guidance(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory(prefix=TEST_TEMP_PREFIX) as temporary:
            installer = mock.Mock(home=Path(temporary), repo=REPO)
            module.install_remote_skills(installer, {"remote": {"probe": {"ssh": "probe-alias"}}}, REPO)
            text = installer.write_bytes.call_args.args[1].decode()
            sentence = "The tool passes a headless system prompt telling the remote session to keep long jobs in the foreground or under setsid nohup; `--no-preamble` skips it."
            self.assertEqual(text.count(sentence), 1)
            self.assertLess(text.index("3. Long prompts"), text.index(sentence))
            self.assertLess(text.index(sentence), text.index("4. Follow-ups"))

    def stale_remote_skill_fixture(self, name):
        home = self.new_home(name + "-home")
        copied = self.copy_repo_without_local_machine_files(name + "-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["remote"] = {"alpha": {"ssh": "alpha"}, "beta": {"ssh": "beta"}}
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return home, copied, machine_path, machine

    def test_stale_remote_skill_removed_and_quiet_on_retry(self):
        home, copied, machine_path, machine = self.stale_remote_skill_fixture("remote-removal")
        skills = home / ".claude" / "skills"
        retired = skills / "alpha"
        active = skills / "beta" / "SKILL.md"
        self.assertTrue((retired / "SKILL.md").is_file())
        original = active.read_bytes()
        del machine["remote"]["alpha"]
        machine_path.write_text(json.dumps(machine), encoding="utf-8")

        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn(f"ACTION  {retired}  (removed)", result.stdout.splitlines())
        self.assertFalse(retired.exists())
        self.assertEqual(active.read_bytes(), original)

        repeated = self.run_install(home, copied)
        self.assertEqual(repeated.returncode, 0, repeated.stderr or repeated.stdout)
        self.assertNotIn(str(retired), repeated.stdout)

    def test_stale_remote_skill_dry_run_reports_removal(self):
        home, copied, machine_path, machine = self.stale_remote_skill_fixture("remote-dry-run")
        retired = home / ".claude" / "skills" / "alpha"
        skill = retired / "SKILL.md"
        original = skill.read_bytes()
        del machine["remote"]["alpha"]
        machine_path.write_text(json.dumps(machine), encoding="utf-8")

        result = self.run_install(home, copied, ["--dry-run"])
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn(f"ACTION  {retired}  (would remove)", result.stdout.splitlines())
        self.assertEqual(skill.read_bytes(), original)

    def test_stale_remote_skill_cleanup_keeps_extra_files_and_unmarked_skills(self):
        home, copied, machine_path, machine = self.stale_remote_skill_fixture("remote-extra-files")
        skills = home / ".claude" / "skills"
        retired = skills / "alpha"
        kept = skills / "beta"
        extra = kept / "notes.txt"
        extra.write_bytes(b"fixture notes\n")
        original = (kept / "SKILL.md").read_bytes()
        manual = skills / "manual" / "SKILL.md"
        manual.parent.mkdir()
        manual.write_bytes(b"fixture skill\n")
        del machine["remote"]
        machine_path.write_text(json.dumps(machine), encoding="utf-8")

        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertFalse(retired.exists())
        self.assertEqual((kept / "SKILL.md").read_bytes(), original)
        self.assertEqual(extra.read_bytes(), b"fixture notes\n")
        self.assertEqual(manual.read_bytes(), b"fixture skill\n")
        self.assertEqual(
            [line for line in result.stdout.splitlines() if str(kept) in line],
            [f"ACTION  {kept}  (skipped (extra files; remove them by hand to retire this remote skill))"],
        )
        self.assertNotIn(str(manual.parent), result.stdout)

    def test_stale_remote_skill_keeps_quoted_marker_and_renamed_copy(self):
        home, copied, machine_path, machine = self.stale_remote_skill_fixture("remote-unowned")
        skills = home / ".claude" / "skills"
        generated = (skills / "alpha" / "SKILL.md").read_text(encoding="utf-8")
        marker = next(line for line in generated.splitlines() if line.startswith("Written by install.py"))
        unowned = {
            "manual": f"---\nname: gamma\n---\n{marker.replace('remote.alpha', 'remote.manual')}\n",
            "renamed": generated,
            "quoted": f"---\nname: quoted\n---\n> {marker.replace('remote.alpha', 'remote.quoted')}\n",
        }
        for name, content in unowned.items():
            skill = skills / name / "SKILL.md"
            skill.parent.mkdir()
            skill.write_text(content, encoding="utf-8")
        del machine["remote"]
        machine_path.write_text(json.dumps(machine), encoding="utf-8")

        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertFalse((skills / "alpha").exists())
        for name, content in unowned.items():
            with self.subTest(name=name):
                self.assertEqual((skills / name / "SKILL.md").read_text(encoding="utf-8"), content)
                self.assertNotIn(str(skills / name), result.stdout)

    def test_stale_remote_skill_keeps_repository_skill(self):
        home, copied, machine_path, machine = self.stale_remote_skill_fixture("remote-repo-skill")
        folder = home / ".claude" / "skills" / "alpha"
        source = copied / "claude" / "skills" / "alpha"
        shutil.copytree(folder, source)
        del machine["remote"]["alpha"]
        machine_path.write_text(json.dumps(machine), encoding="utf-8")

        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual((folder / "SKILL.md").read_bytes(), (source / "SKILL.md").read_bytes())
        self.assertEqual([line for line in result.stdout.splitlines() if str(folder) in line], [f"ACTION  {folder}  (unchanged)"])

    def test_stale_remote_skill_reports_unreadable_folder(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            with contextlib.redirect_stdout(io.StringIO()):
                module.install_remote_skills(installer, {"remote": {"alpha": {}}}, REPO)
            folder = home / ".claude" / "skills" / "alpha"
            original = (folder / "SKILL.md").read_bytes()
            for method in ("resolve", "iterdir"):
                real_method = getattr(Path, method)

                def unreadable(path, *args, **kwargs):
                    if path == folder:
                        raise OSError("fixture folder error")
                    return real_method(path, *args, **kwargs)

                with self.subTest(method=method):
                    with mock.patch.object(Path, method, unreadable), contextlib.redirect_stdout(io.StringIO()) as output:
                        module.install_remote_skills(installer, {}, REPO)
                    self.assertEqual(output.getvalue().splitlines(), [f"ACTION  {folder}  (skipped (unreadable: fixture folder error))"])
                    self.assertEqual((folder / "SKILL.md").read_bytes(), original)

    def test_stale_remote_skill_reports_linked_folder(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            target = home / "linked-target"
            target.mkdir()
            folder = home / ".claude" / "skills" / "alpha"
            folder.parent.mkdir(parents=True)
            try:
                if os.name == "nt":
                    import _winapi

                    _winapi.CreateJunction(str(target), str(folder))
                else:
                    folder.symlink_to(target, target_is_directory=True)
            except (AttributeError, ImportError, OSError) as exc:
                self.skipTest(f"linked folder creation unavailable: {exc}")
            skill = target / "SKILL.md"
            content = f"---\nname: alpha\n---\n{module.remote_skill_marker_line('alpha')}\n"
            skill.write_text(content, encoding="utf-8")

            with contextlib.redirect_stdout(io.StringIO()) as output:
                module.install_remote_skills(installer, {}, REPO)
            self.assertEqual(output.getvalue().splitlines(), [f"ACTION  {folder}  (skipped (not a plain folder))"])
            self.assertEqual(folder.resolve(), target)
            self.assertEqual(skill.read_text(encoding="utf-8"), content)

    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix=TEST_TEMP_PREFIX)
        cls.base = Path(cls.temporary.name).resolve()

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def new_home(self, name):
        path = self.base / name
        path.mkdir()
        return path

    def bundle_home(self, copied):
        return copied.with_name(copied.name + "-builder-home")

    def bundle_terms_file(self, copied):
        return self.bundle_home(copied) / ".claude" / "local" / "bundle-terms" / "probe.txt"

    def copy_repo_without_local_machine_files(self, name, client=None, terms=True):
        copied = self.base / name
        copied.mkdir()
        ignore_local = shutil.ignore_patterns("*.local.json", "*.local.md", "*.bundle-terms.txt", "__pycache__")
        for directory in (
            ".claude",
            "machines",
            "claude",
            "templates",
            "codex",
            "tools",
            "publish",
            "monitor",
        ):
            source = REPO / directory
            if source.exists():
                shutil.copytree(source, copied / directory, ignore=ignore_local)
        shutil.copy2(REPO / "install-manifest.json", copied / "install-manifest.json")
        shutil.copy2(REPO / "install.py", copied / "install.py")
        if TEST_MACHINE == "fixture" and BUNDLE_BUILD_TESTS:
            machine = {
                "name": TEST_MACHINE,
                "client": True,
                "owns": [],
                "os": "windows",
                "codex_model": "gpt-6.2-sol",
                "statusline": True,
                "health": None,
                "settings": {
                    "permissions_allow": ["Bash(fixture-inspect *)", "PowerShell(fixture-inspect *)"],
                    "permissions_deny": ["Read(//**/fixture-private.json)"],
                    "permissions_ask": ["Bash(fixture-update *)", "PowerShell(fixture-update *)"],
                    "env": {"CLAUDE_CODE_SUBAGENT_MODEL": "sonnet"},
                    "cleanupPeriodDays": 90,
                    "autoMode_environment": None,
                    "autoMode_allow": [],
                },
                "remove_allow_rules": [],
                "project_settings_moves": [],
                "delete": [
                    ".claude/hooks/dbg.ps1",
                    ".claude/hooks/codex-first-guard.ps1",
                    ".claude/hooks/secret-guard.ps1",
                    ".claude/hooks/codex-first-guard.sh",
                    ".claude/hooks/load-context.sh",
                    ".claude/skills/checkpoint",
                    ".claude/skills/audit",
                    ".claude/skills/unslop",
                ],
                "_note": "Synthetic profile for installer tests.",
            }
            (copied / "machines" / f"{TEST_MACHINE}.json").write_text(json.dumps(machine), encoding="utf-8")
            (copied / "machines" / f"{TEST_MACHINE}.md").write_text("# Fixture machine\n", encoding="utf-8", newline="\n")
        for machine_path in (copied / "machines").glob("*.json"):
            machine = read_json_test(machine_path)
            machine["owns"] = []
            if machine_path.stem == TEST_MACHINE:
                machine["design"] = False
                if client is not None:
                    machine["client"] = client
            machine_path.write_text(json.dumps(machine), encoding="utf-8")
        terms_path = self.bundle_terms_file(copied)
        terms_path.parent.mkdir(parents=True)
        if terms:
            terms_path.write_text(
                "bundleprobe" + " exclusion\n", encoding="utf-8"
            )
            self.declare_bundle_domains(copied, ["probe"])
        return copied

    def declare_bundle_domains(self, copied, domains):
        (copied / "machines" / "domain-owner.json").write_text(json.dumps({"client": False, "owns": domains}), encoding="utf-8")

    def initialize_bundle_git(self, copied):
        for arguments in (
            ["git", "init", "-q"],
            ["git", "add", "machines"],
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "core.hooksPath=", "commit", "-qm", "Test fixture"],
        ):
            result = subprocess.run(arguments, cwd=copied, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)

    def run_install(self, home, repo, extra=None):
        command = [
            sys.executable,
            str(REPO / "install.py"),
            "--machine",
            TEST_MACHINE,
            "--home",
            str(home),
            "--repo",
            str(repo),
            "--no-tests",
        ]
        if extra:
            command.extend(extra)
        return subprocess.run(command, capture_output=True, text=True, check=False)

    def run_bundle(self, copied, output, home=None):
        return subprocess.run(
            [
                sys.executable,
                str(REPO / "install.py"),
                "--bundle",
                TEST_MACHINE,
                "--out",
                str(output),
                "--repo",
                str(copied),
                "--home",
                str(home if home is not None else self.bundle_home(copied)),
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    def pack_fixture(self, name):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        copied = self.copy_repo_without_local_machine_files(name + "-repo")
        codex = copied / "codex"
        codex.mkdir(exist_ok=True)
        for filename, content in (("AGENTS.md", "fixturetool\n"), ("config.template.toml", "fixturetool = true\n")):
            path = codex / filename
            if not path.is_file():
                path.write_bytes(content.encode("utf-8"))
        home = self.new_home(name + "-home")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine.pop("packs", None)
        machine.pop("bundle_exclude", None)
        machine_path.write_bytes(module.json_bytes(machine))
        folder = copied / "claude" / "packs" / "fixturepack"
        skill = folder / "skills" / "fixtureskill"
        skill.mkdir(parents=True)
        delimiter = "-" * 3
        (skill / "SKILL.md").write_text(f"{delimiter}\nname: fixtureskill\n{delimiter}\n\nfixtureskill\n", encoding="utf-8")
        (folder / "PACK.md").write_text("fixturepack\n", encoding="utf-8")
        for directory in ("tools", "templates", "tests"):
            (folder / directory).mkdir()
        (folder / "tools" / "fixturetool.py").write_text("print('fixturetool')\n", encoding="utf-8")
        (folder / "templates" / "fixturetool.md").write_text("fixturetool\n", encoding="utf-8")
        (folder / "tests" / "fixturetool_test.py").write_text("from pathlib import Path\nPath('fixturetool').write_text('fixtureskill', encoding='utf-8')\n", encoding="utf-8")
        return module, copied, home, machine, folder

    def pack_bundle_entries(self, module, copied, machine):
        return module.bundle_file_entries(copied, TEST_MACHINE, "date", "gate", harvest=(copied / "tools" / "harvest.py").is_file(), machine=machine)

    def test_packs_absent_bundle_and_install(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-absent")
        entries = dict(self.pack_bundle_entries(module, copied, machine))
        self.assertFalse(any(path.startswith("claude/packs/") for path in entries))
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertFalse((home / ".claude" / "skills" / "fixtureskill").exists())
        self.assertEqual(read_json_test(home / ".claude" / "local" / "pack-skills.json"), {"skills": []})
        self.assertFalse((folder / "fixturetool").exists())

    def test_base_skills_first_install_and_recorded_retirement(self):
        module, copied, home, machine, folder = self.pack_fixture("base-skills-retired")
        sources = copied / "claude" / "skills"
        source = sources / "fixtureskill"
        source.mkdir()
        (source / "SKILL.md").write_bytes(b"fixtureskill\n")
        destination = home / ".claude" / "skills" / source.name
        synced = destination.with_name("synced") / "SKILL.md"
        synced.parent.mkdir(parents=True)
        synced.write_bytes(b"synced\n")
        record = home / ".claude" / "local" / "base-skills.json"
        names = sorted(path.name for path in sources.iterdir() if path.is_dir())

        self.assertFalse(record.exists())
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual((destination / "SKILL.md").read_bytes(), b"fixtureskill\n")
        self.assertEqual(synced.read_bytes(), b"synced\n")
        self.assertEqual(read_json_test(record), {"skills": names})

        local_edit = b"local edit to a retired skill\n"
        (destination / "SKILL.md").write_bytes(local_edit)
        (source / "SKILL.md").unlink()
        source.rmdir()
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertFalse(destination.exists())
        self.assertEqual(synced.read_bytes(), b"synced\n")
        self.assertEqual(read_json_test(record), {"skills": [name for name in names if name != source.name]})
        backup_path = destination.relative_to(home) / "SKILL.md"
        backups = list(record.parent.glob(f"backup-*/{backup_path.as_posix()}"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), local_edit)

    def assert_retired_base_skill_preserves_link(self, create_link):
        with self.gh_credentials_fixture() as (module, installer, home):
            target = home / "linked-target"
            target.mkdir()
            skill = target / "SKILL.md"
            content = b"linked skill content\n"
            skill.write_bytes(content)
            folder = home / ".claude" / "skills" / "fixtureskill"
            folder.parent.mkdir(parents=True)
            record = home / ".claude" / "local" / "base-skills.json"
            record.parent.mkdir(parents=True)
            previous = {"skills": [folder.name]}
            record.write_bytes(module.json_bytes(previous))
            create_link(folder, target)
            self.assertEqual(folder.resolve(strict=True), target)

            with contextlib.redirect_stdout(io.StringIO()) as output:
                module.install_base_skills(installer, home / "repo")
            self.assertIn(f"ACTION  {folder}  (skipped (not a plain folder))", output.getvalue().splitlines())
            self.assertEqual(folder.resolve(strict=True), target)
            self.assertEqual(skill.read_bytes(), content)
            self.assertEqual(read_json_test(record), previous)
            self.assertIsNone(installer.backup_root)

    @unittest.skipUnless(os.name == "nt", "junctions require Windows")
    def test_retired_base_skill_preserves_junction(self):
        def create_junction(folder, target):
            try:
                result = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", folder.name, os.path.relpath(target, folder.parent)],
                    cwd=folder.parent, capture_output=True, text=True, check=False,
                )
            except OSError as exc:
                self.skipTest(f"junction creation unavailable: {exc}")
            if result.returncode:
                self.skipTest(f"junction creation unavailable: {result.stderr or result.stdout}")
            self.assertFalse(folder.is_symlink())

        self.assert_retired_base_skill_preserves_link(create_junction)

    def test_retired_base_skill_preserves_symlink(self):
        def create_symlink(folder, target):
            try:
                folder.symlink_to(target, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"symlink creation unavailable: {exc}")

        self.assert_retired_base_skill_preserves_link(create_symlink)

    def test_base_skills_dry_run_leaves_home_and_record_untouched(self):
        module, copied, home, machine, folder = self.pack_fixture("base-skills-dry-run")
        destination = home / ".claude" / "skills" / "fixtureskill"
        destination.mkdir(parents=True)
        record = home / ".claude" / "local" / "base-skills.json"
        installer = module.Installer(home, copied, True)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            module.install_base_skills(installer, copied)
        self.assertNotIn(f"ACTION  {destination}  (would remove)", output.getvalue())
        self.assertFalse(record.exists())

        record.parent.mkdir(parents=True)
        original = module.json_bytes({"skills": [destination.name]})
        record.write_bytes(original)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            module.install_base_skills(installer, copied)
        self.assertIn(f"ACTION  {destination}  (would remove)", output.getvalue())
        self.assertIn(f"ACTION  {record}  (would write)", output.getvalue())
        self.assertTrue(destination.is_dir())
        self.assertEqual(record.read_bytes(), original)

    def test_base_skill_moved_to_pack_is_not_removed(self):
        module, copied, home, machine, folder = self.pack_fixture("base-skill-moved-to-pack")
        pack_source = folder / "skills" / "fixtureskill"
        base_source = copied / "claude" / "skills" / pack_source.name
        pack_source.rename(base_source)
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        local = home / ".claude" / "local"
        record = local / "base-skills.json"
        self.assertIn(base_source.name, read_json_test(record)["skills"])

        base_source.rename(pack_source)
        machine["packs"] = ["fixturepack"]
        (copied / "machines" / f"{TEST_MACHINE}.json").write_bytes(module.json_bytes(machine))
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        destination = home / ".claude" / "skills" / pack_source.name
        self.assertNotIn(f"ACTION  {destination}  (removed)", result.stdout)
        self.assertIn(f"ACTION  {destination}  (unchanged)", result.stdout)
        self.assertEqual((destination / "SKILL.md").read_bytes(), (pack_source / "SKILL.md").read_bytes())
        self.assertNotIn(pack_source.name, read_json_test(record)["skills"])
        self.assertEqual(read_json_test(local / "pack-skills.json"), {"skills": [pack_source.name]})

    def test_base_skills_ignore_invalid_records_and_retry_failed_removals(self):
        module, copied, home, machine, folder = self.pack_fixture("base-skills-retry")
        destination = home / ".claude" / "skills" / "fixtureskill"
        destination.mkdir(parents=True)
        record = home / ".claude" / "local" / "base-skills.json"
        record.parent.mkdir(parents=True)
        installer = module.Installer(home, copied, False)
        names = sorted(path.name for path in (copied / "claude" / "skills").iterdir() if path.is_dir())
        for content in (b"\xff", b"{", b"[]", b'{"skills": null}', b'{"skills": ["fixtureskill", "../synced"]}'):
            with self.subTest(content=content), contextlib.redirect_stdout(io.StringIO()):
                record.write_bytes(content)
                module.install_base_skills(installer, copied)
                self.assertTrue(destination.is_dir())
                self.assertEqual(read_json_test(record), {"skills": names})

        record.write_bytes(module.json_bytes({"skills": [destination.name]}))
        with mock.patch.object(installer, "remove", return_value=False) as remove, contextlib.redirect_stdout(io.StringIO()):
            module.install_base_skills(installer, copied)
        remove.assert_called_once_with(destination)
        self.assertTrue(destination.is_dir())
        self.assertEqual(read_json_test(record), {"skills": sorted([*names, destination.name])})
        with contextlib.redirect_stdout(io.StringIO()):
            module.install_base_skills(installer, copied)
        self.assertFalse(destination.exists())
        self.assertEqual(read_json_test(record), {"skills": names})

    def test_packs_listed_bundle_install_and_pack_tests(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-listed")
        (folder / "tests" / "helper.py").write_text("value = 'fixtureskill'\n", encoding="utf-8")
        (folder / "tools" / "fixturetool.py").write_text("value = 'fixturetool'\n", encoding="utf-8")
        (folder / "tests" / "fixturetool_test.py").write_text("import sys\nfrom pathlib import Path\nimport helper\nsys.path.insert(0, str(Path(__file__).resolve().parents[1]))\nfrom tools import fixturetool\nassert fixturetool.value == 'fixturetool'\nPath('fixturetool').write_text(helper.value, encoding='utf-8')\n", encoding="utf-8")
        machine["packs"] = ["fixturepack"]
        (copied / "machines" / f"{TEST_MACHINE}.json").write_bytes(module.json_bytes(machine))
        entries = dict(self.pack_bundle_entries(module, copied, machine))
        for relative in ("PACK.md", "skills/fixtureskill/SKILL.md", "tools/fixturetool.py", "templates/fixturetool.md", "tests/fixturetool_test.py"):
            self.assertIn("claude/packs/fixturepack/" + relative, entries)
        options = module.parse_args([])
        options.update(machine=TEST_MACHINE, repo=copied, home=home)
        original_run = module.subprocess.run
        hooks_path = str(home / ".claude" / "hooks" / "hooks_test.py")

        def run(command, **kwargs):
            if command == [sys.executable, hooks_path]:
                return subprocess.CompletedProcess(command, 0)
            return original_run(command, **kwargs)

        with mock.patch.object(module.subprocess, "run", side_effect=run) as calls, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(module.install(options), 0)
        self.assertTrue((home / ".claude" / "skills" / "fixtureskill" / "SKILL.md").is_file())
        self.assertEqual(read_json_test(home / ".claude" / "local" / "pack-skills.json"), {"skills": ["fixtureskill"]})
        self.assertEqual((folder / "fixturetool").read_text(encoding="utf-8"), "fixtureskill")
        commands = [call.args[0] for call in calls.call_args_list]
        pack_command = [sys.executable, str(folder / "tests" / "fixturetool_test.py")]
        self.assertLess(commands.index([sys.executable, hooks_path]), commands.index(pack_command))
        self.assertFalse((home / ".claude" / "templates" / "fixturetool.md").exists())

    def test_pack_folder_missing_refused_before_writes(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-missing")
        machine["packs"] = ["fixturetool"]
        with self.assertRaisesRegex(ValueError, "pack folder missing: claude/packs/fixturetool"):
            module.validate_packs(machine, copied, lambda key: "fixturepack")
        with self.assertRaisesRegex(ValueError, "pack folder missing"):
            self.pack_bundle_entries(module, copied, machine)
        (copied / "machines" / f"{TEST_MACHINE}.json").write_bytes(module.json_bytes(machine))
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn("pack folder missing", result.stdout)
        self.assertEqual(list(home.iterdir()), [])

    def test_pack_skill_collision_with_base_refused_before_writes(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-collision")
        base = next(path for path in sorted((copied / "claude" / "skills").iterdir()) if path.is_dir())
        (folder / "skills" / base.name).mkdir()
        with self.assertRaisesRegex(ValueError, "pack skill collides with a base skill: " + re.escape(base.name)):
            module.pack_skill_sources(copied, ["fixturepack"])
        machine["packs"] = ["fixturepack"]
        (copied / "machines" / f"{TEST_MACHINE}.json").write_bytes(module.json_bytes(machine))
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn("collides with a base skill", result.stdout)
        self.assertEqual(list(home.iterdir()), [])

    def test_pack_skill_collision_between_packs(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-collision-pair")
        shutil.copytree(folder, folder.with_name("fixturetool"))
        with self.assertRaisesRegex(ValueError, "pack skill collides with another pack: fixtureskill"):
            module.pack_skill_sources(copied, ["fixturepack", "fixturetool"])

    def test_pack_skill_collision_with_base_ignores_case(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-case-collision")
        shutil.copytree(folder / "skills" / "fixtureskill", copied / "claude" / "skills" / "Fixtureskill")
        with self.assertRaisesRegex(ValueError, "pack skill collides with a base skill: fixtureskill"):
            module.pack_skill_sources(copied, ["fixturepack"])
        machine["packs"] = ["fixturepack"]
        (copied / "machines" / f"{TEST_MACHINE}.json").write_bytes(module.json_bytes(machine))
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn("pack skill collides with a base skill: fixtureskill", result.stdout)
        self.assertEqual(list(home.iterdir()), [])

    def test_pack_removed_cleans_recorded_skills_only(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-removed")
        machine["packs"] = ["fixturepack"]
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine_path.write_bytes(module.json_bytes(machine))
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        base = next(path for path in sorted((copied / "claude" / "skills").iterdir()) if path.is_dir())
        base_before = module.tree_snapshot(home / ".claude" / "skills" / base.name)
        unrecorded = home / ".claude" / "skills" / "fixturetool" / "SKILL.md"
        unrecorded.parent.mkdir()
        unrecorded.write_text("fixturetool\n", encoding="utf-8")
        machine.pop("packs")
        machine_path.write_bytes(module.json_bytes(machine))
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertFalse((home / ".claude" / "skills" / "fixtureskill").exists())
        self.assertEqual(read_json_test(home / ".claude" / "local" / "pack-skills.json"), {"skills": []})
        self.assertEqual(module.tree_snapshot(home / ".claude" / "skills" / base.name), base_before)
        self.assertEqual(unrecorded.read_text(encoding="utf-8"), "fixturetool\n")

    def test_pack_skill_promoted_to_base_survives_install(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-promoted")
        source = folder / "skills" / "fixtureskill"
        shutil.copytree(source, copied / "claude" / "skills" / "fixtureskill")
        record = home / ".claude" / "local" / "pack-skills.json"
        record.parent.mkdir(parents=True)
        record.write_bytes(module.json_bytes({"skills": ["fixtureskill"]}))
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        installed = home / ".claude" / "skills" / "fixtureskill" / "SKILL.md"
        self.assertTrue(installed.is_file())
        self.assertEqual(installed.read_bytes(), (source / "SKILL.md").read_bytes())
        self.assertEqual(read_json_test(record), {"skills": []})

    def test_pack_remote_skill_collision_refused_before_writes(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-remote-collision")
        machine["packs"] = ["fixturepack"]
        machine["remote"] = {"fixtureskill": {"ssh": "fixturetool"}}
        (copied / "machines" / f"{TEST_MACHINE}.json").write_bytes(module.json_bytes(machine))
        sources = module.pack_skill_sources(copied, machine["packs"])
        with self.assertRaisesRegex(ValueError, "remote.fixtureskill conflicts with a repository skill"):
            module.check_remote_skills(machine, home, copied, sources)
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn("remote.fixtureskill conflicts with a repository skill", result.stdout)
        self.assertEqual(list(home.iterdir()), [])

    def test_pack_link_check_outside_refused_inside_missing_allowed(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-links")
        machine["packs"] = ["fixturepack"]
        markdown = folder / "PACK.md"
        markdown.write_text("[fixturetool](../../common/x.md)\n", encoding="utf-8")
        with self.assertRaisesRegex(module.BundleRefusal, "pack link outside the pack: claude/packs/fixturepack/PACK.md: ../../common/x.md"):
            self.pack_bundle_entries(module, copied, machine)
        for content in (
            "[fixturetool](<../../common/x.md>)\n",
            "  [fixturetool]: ../../common/x.md\n",
            "[fixturetool]: <../../common/x.md>\n",
            "[fixturetool](/fixturetool)\n",
            "[fixturetool](\\fixturetool)\n",
            '[fixturetool](../../x.md "fixturetool")\n',
            '[fixturetool](<../../x.md> "fixturetool")\n',
            "[fixturetool](%2E%2E/%2E%2E/x.md)\n",
            "[fixturetool](%2Ffixturetool)\n",
        ):
            with self.subTest(content=content):
                markdown.write_text(content, encoding="utf-8")
                with self.assertRaisesRegex(module.BundleRefusal, "pack link outside the pack"):
                    self.pack_bundle_entries(module, copied, machine)
        markdown.write_text("[fixturetool](references/x.md)\n[fixturetool](references/x%20y.md)\n[fixturetool](#fixturetool)\n[fixturetool](C:/fixturetool)\n  [fixturetool]: references/x.md\n", encoding="utf-8")
        self.assertIn("claude/packs/fixturepack/PACK.md", dict(self.pack_bundle_entries(module, copied, machine)))
        allowed = markdown.read_text(encoding="utf-8")
        for fence in (chr(96) * 3, "~~~"):
            with self.subTest(fence=fence):
                markdown.write_text(allowed + f"\n{fence}\n[fixturetool](../../y.md)\n[fixturetool]: ../../x.md\n{fence}\n", encoding="utf-8")
                self.pack_bundle_entries(module, copied, machine)
        markdown.write_text(allowed + chr(96) + "[fixturetool](../../y.md)" + chr(96) + "\n", encoding="utf-8")
        self.pack_bundle_entries(module, copied, machine)
        nested = folder / "skills" / "fixtureskill" / "SKILL.md"
        nested.write_text(nested.read_text(encoding="utf-8") + "\n[fixturetool](../../../../common/x.md)\n", encoding="utf-8")
        with self.assertRaisesRegex(module.BundleRefusal, "pack link outside the pack"):
            self.pack_bundle_entries(module, copied, machine)

    def test_bundle_exclude_names_prefixes_empty_and_validation(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-exclude")
        shutil.copytree(folder / "skills" / "fixtureskill", copied / "claude" / "skills" / "Fixtureskill")
        shutil.copytree(folder / "skills" / "fixtureskill", copied / "claude" / "skills" / "fixturesecond")
        original = dict(self.pack_bundle_entries(module, copied, machine))
        self.assertIn("claude/skills/Fixtureskill/SKILL.md", original)
        self.assertTrue(any(path.startswith("claude/skills/fixturesecond/") for path in original))
        self.assertIn("codex/AGENTS.md", original)
        machine["bundle_exclude"] = ["fixturesecond", "codex/"]
        entries = dict(self.pack_bundle_entries(module, copied, machine))
        self.assertFalse(any(path.startswith(("claude/skills/fixturesecond/", "codex/")) for path in entries))
        self.assertIn(b"Excluded by the machine file: fixturesecond, codex/\n", entries["INSTALL.md"])
        self.assertNotIn(b"codex/AGENTS.md\n", entries["MANIFEST.txt"])
        machine["bundle_exclude"] = ["FIXTURESECOND", "CODEX/", "fixturetool/"]
        with contextlib.redirect_stdout(io.StringIO()) as output:
            mixed = dict(self.pack_bundle_entries(module, copied, machine))
        self.assertEqual(output.getvalue(), "bundle_exclude: no entry matched fixturetool/\n")
        self.assertEqual(set(mixed), set(entries))
        machine["bundle_exclude"] = []
        self.assertEqual(dict(self.pack_bundle_entries(module, copied, machine)), original)
        machine["bundle_exclude"] = ["fixtureskill"]
        folded = dict(self.pack_bundle_entries(module, copied, machine))
        self.assertFalse(any(path.startswith("claude/skills/Fixtureskill/") for path in folded))
        for value in ("fixturesecond", None, [""], [" "], [1], ["codex/AGENTS.md"], [" fixturesecond"], ["fixturesecond "], ["codex/ "], ["\tcodex/"]):
            with self.subTest(value=value):
                machine["bundle_exclude"] = value
                with self.assertRaisesRegex(ValueError, "fixturepack: bundle_exclude must be a list"):
                    module.validate_bundle_exclude(machine, lambda key: "fixturepack")
                with self.assertRaisesRegex(ValueError, "bundle_exclude must be a list"):
                    self.pack_bundle_entries(module, copied, machine)
        (copied / "machines" / f"{TEST_MACHINE}.local.json").write_bytes(module.json_bytes({"bundle_exclude": "fixturesecond"}))
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn(f"{TEST_MACHINE}.local.json: bundle_exclude must be a list", result.stdout)
        self.assertEqual(list(home.iterdir()), [])

    def test_conditional_codex_copy_missing_and_present(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-codex")
        agents = copied / "codex" / "AGENTS.md"
        content = agents.read_bytes()
        agents.unlink()
        (copied / "codex" / "config.template.toml").unlink()
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertFalse((home / ".codex" / "AGENTS.md").exists())
        self.assertNotIn(str(agents), result.stdout)
        agents.write_bytes(content)
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual((home / ".codex" / "AGENTS.md").read_bytes(), content)

    @unittest.skipUnless((REPO / "codex").is_dir(), "codex folder is absent from this bundle")
    def test_codex_agents_excluded_in_real_and_dry_run(self):
        copied = self.copy_codex_effort_repo("codex-excluded-repo")
        self.assertTrue((copied / "codex" / "AGENTS.md").is_file())
        path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(path)
        machine["codex_effort"] = None
        for name, entry, extra in (("real", "codex/", []), ("dry", "CODEX/", ["--dry-run"])):
            with self.subTest(name=name):
                machine["bundle_exclude"] = [entry]
                path.write_text(json.dumps(machine), encoding="utf-8")
                home = self.new_home(f"codex-excluded-{name}-home")
                result = self.run_install(home, copied, extra)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                destination = home / ".codex" / "AGENTS.md"
                actions = [line for line in result.stdout.splitlines() if line.startswith(f"ACTION  {destination}  ")]
                self.assertEqual(actions, [f"ACTION  {destination}  (skipped (codex/ is excluded for this machine))"])
                self.assertFalse((home / ".codex").exists())

    def test_codex_agents_excluded_without_source_is_silent(self):
        copied = self.copy_codex_effort_repo("codex-absent-repo")
        if (copied / "codex").is_dir():
            shutil.rmtree(copied / "codex")
        path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(path)
        machine["codex_effort"] = None
        machine["bundle_exclude"] = ["codex/"]
        path.write_text(json.dumps(machine), encoding="utf-8")
        home = self.new_home("codex-absent-home")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertNotIn(".codex", result.stdout + result.stderr)
        self.assertFalse((home / ".codex").exists())

    @unittest.skipUnless((REPO / "codex").is_dir(), "codex folder is absent from this bundle")
    def test_codex_agents_copied_when_local_exclusions_name_only_the_skill(self):
        copied = self.copy_codex_effort_repo("codex-included-repo")
        path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(path)
        machine["codex_effort"] = None
        machine["bundle_exclude"] = ["codex/"]
        path.write_text(json.dumps(machine), encoding="utf-8")
        local = copied / "machines" / f"{TEST_MACHINE}.local.json"
        local.write_text(json.dumps({"bundle_exclude": ["codex"]}), encoding="utf-8")
        home = self.new_home("codex-included-home")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual((home / ".codex" / "AGENTS.md").read_bytes(), (copied / "codex" / "AGENTS.md").read_bytes())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_without_codex_sources_succeeds(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-bundle-no-codex")
        for filename in ("AGENTS.md", "config.template.toml"):
            (copied / "codex" / filename).unlink()
        output = self.base / "packs-bundle-no-codex.zip"
        result = self.run_bundle(copied, output)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        with zipfile.ZipFile(output) as archive:
            self.assertFalse(any(path.startswith("codex/") for path in archive.namelist()))
            self.assertIn("install.py", archive.namelist())

    def test_packs_validation_rejects_string_and_invalid_names(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-validation")
        for packs in (["fixturepack", "fixturepack"], ["fixturepack", "FIXTUREPACK"]):
            with self.subTest(packs=packs):
                with self.assertRaisesRegex(ValueError, "fixturepack: packs must not repeat a pack name"):
                    module.validate_packs({"packs": packs}, copied, lambda key: "fixturepack")
        for value in ("powerbi", None, {}, [""], [" "], [1], ["../fixturepack"], ["fixturepack/x"], ["fixturepack.x"]):
            with self.subTest(value=value):
                machine["packs"] = value
                with self.assertRaisesRegex(ValueError, "fixturepack: packs must be a list of pack folder names"):
                    module.validate_packs(machine, copied, lambda key: "fixturepack")
                with self.assertRaisesRegex(ValueError, "packs must be a list"):
                    self.pack_bundle_entries(module, copied, machine)
        (copied / "machines" / f"{TEST_MACHINE}.local.json").write_bytes(module.json_bytes({"packs": "powerbi"}))
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn(f"{TEST_MACHINE}.local.json: packs must be a list", result.stdout)
        self.assertEqual(list(home.iterdir()), [])

    def test_pack_skills_failed_removal_stays_recorded_for_retry(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-removal-retry")
        installer = module.Installer(home, copied, False)
        sources = module.pack_skill_sources(copied, ["fixturepack"])
        with contextlib.redirect_stdout(io.StringIO()):
            module.install_pack_skills(installer, sources)
        destination = home / ".claude" / "skills" / "fixtureskill"
        record = home / ".claude" / "local" / "pack-skills.json"

        def fail_removal(path):
            installer.failed = True

        with mock.patch.object(installer, "remove", side_effect=fail_removal) as remove, contextlib.redirect_stdout(io.StringIO()):
            module.install_pack_skills(installer, {})
        remove.assert_called_once_with(destination)
        self.assertTrue(installer.failed)
        self.assertTrue(destination.is_dir())
        self.assertEqual(read_json_test(record), {"skills": ["fixtureskill"]})
        with contextlib.redirect_stdout(io.StringIO()):
            module.install_pack_skills(module.Installer(home, copied, False), {})
        self.assertFalse(destination.exists())
        self.assertEqual(read_json_test(record), {"skills": []})

    def test_pack_fixture_supplies_omitted_codex_sources(self):
        copy_repo = self.copy_repo_without_local_machine_files

        def copy_without_codex(name):
            copied = copy_repo(name)
            for filename in ("AGENTS.md", "config.template.toml"):
                (copied / "codex" / filename).unlink(missing_ok=True)
            return copied

        with mock.patch.object(self, "copy_repo_without_local_machine_files", side_effect=copy_without_codex):
            module, copied, home, machine, folder = self.pack_fixture("packs-omitted-codex")
        entries = dict(self.pack_bundle_entries(module, copied, machine))
        self.assertEqual(entries["codex/AGENTS.md"], b"fixturetool\n")
        self.assertEqual(entries["codex/config.template.toml"], b"fixturetool = true\n")

    def test_pack_bundle_prevalidated_lists_preserve_original_machine(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-prevalidated")
        for configured in (None, {}):
            with self.subTest(machine=configured), mock.patch.object(module, "validate_packs") as packs, mock.patch.object(module, "validate_bundle_exclude") as excluded, mock.patch.object(module, "bundle_install_text", wraps=module.bundle_install_text) as text:
                module.bundle_file_entries(copied, TEST_MACHINE, "date", "gate", harvest=(copied / "tools" / "harvest.py").is_file(), machine=configured, packs=[], excluded=[])
                packs.assert_not_called()
                excluded.assert_not_called()
                self.assertIs(text.call_args.kwargs["machine"], configured)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_packs_bundle_validates_lists_once_with_local_source(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-validation-once")
        local = copied / "machines" / f"{TEST_MACHINE}.local.json"
        local.write_bytes(module.json_bytes({"packs": ["fixturepack"], "bundle_exclude": ["fixturetool/"]}))
        options = module.parse_args([])
        options.update(bundle=TEST_MACHINE, repo=copied, home=self.bundle_home(copied), out=self.base / "packs-validation-once.zip")
        with mock.patch.object(module, "validate_packs", wraps=module.validate_packs) as packs, mock.patch.object(module, "validate_bundle_exclude", wraps=module.validate_bundle_exclude) as excluded, contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(module.build_bundle(options), 0, output.getvalue())
        packs.assert_called_once()
        excluded.assert_called_once()
        self.assertEqual(packs.call_args.args[2]("packs"), f"machines/{TEST_MACHINE}.local.json")
        self.assertEqual(excluded.call_args.args[1]("bundle_exclude"), f"machines/{TEST_MACHINE}.local.json")

    def test_pack_skills_malformed_record_is_empty_and_dry_run_is_safe(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-record")
        installer = module.Installer(home, copied, False)
        record = home / ".claude" / "local" / "pack-skills.json"
        record.parent.mkdir(parents=True)
        unrecorded = home / ".claude" / "skills" / "fixturetool" / "SKILL.md"
        unrecorded.parent.mkdir(parents=True)
        unrecorded.write_text("fixturetool\n", encoding="utf-8")
        for content in (b"{", b"[]", b'{"skills": null}', b'{"skills": ["../fixturetool"]}'):
            with self.subTest(content=content), contextlib.redirect_stdout(io.StringIO()):
                record.write_bytes(content)
                module.install_pack_skills(installer, {})
                self.assertEqual(read_json_test(record), {"skills": []})
                self.assertTrue(unrecorded.is_file())
        sources = module.pack_skill_sources(copied, ["fixturepack"])
        with contextlib.redirect_stdout(io.StringIO()):
            module.install_pack_skills(installer, sources)
        before = module.tree_snapshot(home)
        with contextlib.redirect_stdout(io.StringIO()):
            module.install_pack_skills(module.Installer(home, copied, True), {})
        self.assertEqual(module.tree_snapshot(home), before)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_packs_bundle_gate_and_unlisted_pack_omitted(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-gate")
        output_path = self.base / "packs-absent.zip"
        result = self.run_bundle(copied, output_path)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        with zipfile.ZipFile(output_path) as archive:
            self.assertFalse(any(path.startswith("claude/packs/") for path in archive.namelist()))
            self.assertIn("codex/AGENTS.md", archive.namelist())
        machine["packs"] = ["fixturepack"]
        (copied / "machines" / f"{TEST_MACHINE}.json").write_bytes(module.json_bytes(machine))
        bundled = self.base / "packs-listed.zip"
        result = self.run_bundle(copied, bundled)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        with zipfile.ZipFile(bundled) as archive:
            self.assertIn("claude/packs/fixturepack/PACK.md", archive.namelist())
            self.assertIn("claude/packs/fixturepack/skills/fixtureskill/SKILL.md", archive.namelist())
        (folder / "PACK.md").write_text("bundleprobe" + " exclusion\n", encoding="utf-8")
        refused = self.base / "packs-refused.zip"
        result = self.run_bundle(copied, refused)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn("GATE claude/packs/fixturepack/PACK.md:1:", result.stdout)
        self.assertFalse(refused.exists())

    def test_pack_tests_failure_and_dry_run(self):
        module, copied, home, machine, folder = self.pack_fixture("packs-test-failure")
        machine["packs"] = ["fixturepack"]
        (copied / "machines" / f"{TEST_MACHINE}.json").write_bytes(module.json_bytes(machine))
        options = module.parse_args([])
        options.update(machine=TEST_MACHINE, repo=copied, home=home)
        original_run = module.subprocess.run

        def run(command, **kwargs):
            if command[0] == sys.executable:
                return subprocess.CompletedProcess(command, 1 if command[-1].endswith("fixturetool_test.py") else 0)
            return original_run(command, **kwargs)

        with mock.patch.object(module.subprocess, "run", side_effect=run), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(module.install(options), 2)
        self.assertIn("install finished with hook test failures", output.getvalue())
        self.assertIn("pack tests failed: fixturepack: fixturetool_test.py\n", output.getvalue())
        options["dry_run"] = True
        with mock.patch.object(module.subprocess, "run", side_effect=run) as calls, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(module.install(options), 0)
        self.assertFalse(any(call.args[0][0] == sys.executable for call in calls.call_args_list))
        self.assertFalse((folder / "fixturetool").exists())

    def test_empty_home_install(self):
        home = self.new_home("empty-home")
        copied = self.copy_codex_effort_repo("empty-repo")
        result = self.run_install(home, repo=copied)
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in (
            home / ".claude" / "CLAUDE.md",
            home / ".claude" / "hooks" / "secret_guard.py",
            home / ".claude" / "hooks" / "gh_credential_helper.py",
            home / ".claude" / "hooks" / "draft_wrap_guard.py",
            home / ".claude" / "hooks" / "context_save_nudge.py",
            home / ".claude" / "hooks" / "pr_brief_nudge.py",
            home / ".claude" / "local" / "machine.json",
            home / ".claude" / "local" / "machine.md",
            home / ".claude" / "local" / "machine.local.md",
            home / ".claude" / "local" / "harness-mode",
        ):
            self.assertTrue(path.is_file(), str(path))
        if (copied / "codex" / "AGENTS.md").is_file():
            self.assertTrue((home / ".codex" / "AGENTS.md").is_file())
        else:
            self.assertFalse((home / ".codex" / "AGENTS.md").exists())
        self.assertEqual(
            read_json_test(home / ".claude" / "keybindings.json"),
            read_json_test(copied / "claude" / "keybindings.json"),
        )
        settings = read_json_test(home / ".claude" / "settings.json")
        commands = [
            hook["command"]
            for entries in settings["hooks"].values()
            for entry in entries
            for hook in entry["hooks"]
        ]
        interpreter = os.path.abspath(sys.executable).replace("\\", "/")
        self.assertTrue(all(interpreter in command for command in commands))
        machine = read_json_test(copied / "machines" / f"{TEST_MACHINE}.json")
        self.assertTrue(
            set(machine["settings"]["permissions_deny"])
            <= set(settings["permissions"]["deny"])
        )
        self.assertEqual(settings["env"]["CLAUDE_CODE_SUBAGENT_MODEL"], "sonnet")
        self.assertEqual(settings["cleanupPeriodDays"], 90)
        self.assertEqual(settings["modelSettings"]["claude-fable-5-1"]["effortLevel"], "medium")
        installed_machine = read_json_test(home / ".claude" / "local" / "machine.json")
        self.assertEqual(installed_machine["codex_effort"], "high")
        expected_effort = machine.get("claude_effort", {
            "claude-fable-5-2": "medium",
            "claude-fable-5-1": "medium",
            "claude-opus-5-6": "high",
            "claude-opus-5-5": "high",
            "claude-sonnet-5-6": "medium",
            "claude-sonnet-5-5": "medium",
            "claude-haiku-5-5": "medium",
        })
        self.assertEqual(installed_machine["claude_effort"], expected_effort)
        self.assertEqual(
            {model: settings["modelSettings"][model]["effortLevel"] for model in expected_effort},
            expected_effort,
        )
        self.assertFalse((home / ".codex" / "config.toml").exists())
        self.assertIn(f'ACTION  {home / ".codex" / "config.toml"}  (skipped (no ~/.codex/config.toml))', result.stdout)
        self.assertNotIn("autoMode", settings)
        self.assertEqual(
            (home / ".claude" / "local" / "machine.local.md").read_text(
                encoding="utf-8"
            ),
            "# No local machine facts on this machine yet "
            f"(machines/{TEST_MACHINE}.local.md was not in the install folder; this file is yours, no install overwrites it).\n"
            "\n"
            "## Who I am, for calibration\n"
            "Not written yet. In Claude Code run /setup: it asks who you are, your git identities and gh account, your Codex model and the rules of your engagement, then writes this file and ~/.claude/local/machine.local.json.\n",
        )
        self.assertEqual(
            (home / ".claude" / "local" / "machine-name").read_text(encoding="utf-8").strip(),
            TEST_MACHINE,
        )
        self.assertEqual(
            (home / ".claude" / "local" / "harness-mode").read_text(
                encoding="utf-8"
            ),
            "bundle\n",
        )

    def test_update_install_records_git_head(self):
        home = self.new_home("update-git-home")
        copied = self.copy_repo_without_local_machine_files("update-git-repo")
        with update_git_environment(home):
            self.initialize_bundle_git(copied)
            commit = subprocess.check_output(["git", "rev-parse", "--verify", "HEAD"], cwd=copied, text=True).strip()
            branch = subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=copied, text=True).strip()
            result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        record = read_json_test(home / ".claude" / "local" / "installed.json")
        self.assertEqual(record, {"folder": str(copied), "commit": commit, "branch": branch})

    def test_update_install_idempotence_and_commit_refresh(self):
        home = self.new_home("update-repeat-home")
        copied = self.copy_repo_without_local_machine_files("update-repeat-repo")
        local = home / ".claude" / "local"
        record = local / "installed.json"
        with update_git_environment(home):
            self.initialize_bundle_git(copied)
            first = self.run_install(home, copied)
            self.assertEqual(first.returncode, 0, first.stderr or first.stdout)
            original = record.read_bytes()
            repeated = self.run_install(home, copied)
            self.assertEqual(repeated.returncode, 0, repeated.stderr or repeated.stdout)
            self.assertEqual(record.read_bytes(), original)
            self.assertEqual(list(local.glob("backup-*")), [])
            subprocess.run(
                ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "core.hooksPath=",
                 "commit", "--allow-empty", "-qm", "Update fixture"],
                cwd=copied, capture_output=True, text=True, check=True,
            )
            commit = subprocess.check_output(["git", "rev-parse", "--verify", "HEAD"], cwd=copied, text=True).strip()
            updated = self.run_install(home, copied)
        self.assertEqual(updated.returncode, 0, updated.stderr or updated.stdout)
        self.assertNotEqual(commit, json.loads(original)["commit"])
        self.assertEqual(read_json_test(record)["commit"], commit)

    def test_update_install_without_git_and_dry_run(self):
        home = self.new_home("update-no-git-home")
        copied = self.copy_repo_without_local_machine_files("update-no-git-repo")
        path = home / ".claude" / "local" / "installed.json"
        self.assertFalse((copied / ".git").exists())
        with update_git_environment(home):
            dry = self.run_install(home, copied, ["--dry-run"])
            self.assertEqual(dry.returncode, 0, dry.stderr or dry.stdout)
            self.assertIn(f"ACTION  {path}  (would write)", dry.stdout)
            self.assertEqual(list(home.iterdir()), [])
            result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        record = read_json_test(path)
        self.assertEqual(record["folder"], str(copied))
        self.assertIsNone(record["commit"])
        self.assertIsNone(record["branch"])

    def test_install_writes_who_i_am_stub_when_local_markdown_missing(self):
        home = self.new_home("identity-stub-home")
        copied = self.copy_repo_without_local_machine_files("identity-stub-repo")
        result = self.run_install(home, repo=copied)
        self.assertEqual(result.returncode, 0, result.stderr)
        stub = (home / ".claude" / "local" / "machine.local.md").read_text(encoding="utf-8")
        self.assertIn("## Who I am, for calibration\n", stub)
        self.assertIn("Not written yet. In Claude Code run /setup:", stub)
        self.assertIn("then writes this file and ~/.claude/local/machine.local.json.\n", stub)
        self.assertIn(f"machines/{TEST_MACHINE}.local.md", stub)

    def test_copy_repo_without_harvest_tooling(self):
        copied = self.copy_repo_without_local_machine_files("copy-without-harvest-source")
        tool = copied / "tools" / "harvest.py"
        if tool.is_file():
            tool.unlink()
        skill = copied / "claude" / "skills" / "harvest"
        self.assertTrue(skill.resolve().is_relative_to(self.base.resolve()))
        if skill.is_dir():
            shutil.rmtree(skill)
        with mock.patch.dict(globals(), REPO=copied):
            result = self.copy_repo_without_local_machine_files("copy-without-harvest-result")
        self.assertTrue((result / "install.py").is_file())
        self.assertFalse((result / "tools" / "harvest.py").exists())
        self.assertFalse((result / "claude" / "skills" / "harvest").exists())

    def test_install_preserves_existing_local_markdown_without_source(self):
        home = self.new_home("identity-preserved-home")
        copied = self.copy_repo_without_local_machine_files("identity-preserved-repo")
        first = self.run_install(home, repo=copied)
        self.assertEqual(first.returncode, 0, first.stderr)
        destination = home / ".claude" / "local" / "machine.local.md"
        custom = b"## Who I am, for calibration\r\nCustom identity.\r\n"
        destination.write_bytes(custom)
        second = self.run_install(home, repo=copied)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(destination.read_bytes(), custom)
        self.assertIn(f"ACTION  {destination}  (unchanged)", second.stdout)

    def test_install_merges_filled_local_markdown_section(self):
        home = self.new_home("identity-merge-home")
        copied = self.copy_repo_without_local_machine_files("identity-merge-repo")
        source = copied / "machines" / f"{TEST_MACHINE}.local.md"
        supplied = "# Machine\n\n- Updated engagement facts.\n\n## Who I am, for calibration\nNot written yet.\n\n## Notes\nSupplied notes.\n"
        source.write_bytes(supplied.encode("utf-8-sig"))
        destination = home / ".claude" / "local" / "machine.local.md"
        destination.parent.mkdir(parents=True)
        personal = "## Who I am, for calibration\nI prefer concise explanations.\n### Details\nI review examples.\n\n"
        original = ("# Machine\n\n- Previous engagement facts.\n\n" + personal + "## Notes\nPrevious notes.\n").encode("utf-8-sig")
        destination.write_bytes(original)
        dry_run = self.run_install(home, copied, ["--dry-run"])
        self.assertEqual(dry_run.returncode, 0, dry_run.stderr or dry_run.stdout)
        self.assertIn(f"ACTION  {destination}  (would write)", dry_run.stdout)
        self.assertEqual(destination.read_bytes(), original)
        self.assertFalse(list(destination.parent.glob("backup-*")))
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        expected = supplied.replace("## Who I am, for calibration\nNot written yet.\n\n", personal).encode("utf-8")
        self.assertEqual(destination.read_bytes(), expected)
        self.assertIn(f"ACTION  {destination}  (written)", result.stdout)
        backups = list(destination.parent.glob("backup-*/.claude/local/machine.local.md"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original)
        repeated = self.run_install(home, copied)
        self.assertEqual(repeated.returncode, 0, repeated.stderr or repeated.stdout)
        self.assertIn(f"ACTION  {destination}  (unchanged)", repeated.stdout)
        self.assertEqual(destination.read_bytes(), expected)

    def test_install_overwrites_placeholder_local_markdown_section(self):
        home = self.new_home("identity-placeholder-home")
        copied = self.copy_repo_without_local_machine_files("identity-placeholder-repo")
        source = copied / "machines" / f"{TEST_MACHINE}.local.md"
        supplied = b"# Machine\n- Updated engagement facts.\n## Who I am, for calibration\nNot written yet.\n"
        source.write_bytes(supplied)
        destination = home / ".claude" / "local" / "machine.local.md"
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"# Machine\n## Who I am, for calibration\nNot written yet. Add a paragraph.\n")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(destination.read_bytes(), supplied)

    def test_install_overwrites_local_markdown_with_filled_source(self):
        home = self.new_home("identity-filled-source-home")
        copied = self.copy_repo_without_local_machine_files("identity-filled-source-repo")
        source = copied / "machines" / f"{TEST_MACHINE}.local.md"
        supplied = b"# Machine\n- Updated engagement facts.\n## Who I am, for calibration\nI prefer examples.\n"
        source.write_bytes(supplied)
        destination = home / ".claude" / "local" / "machine.local.md"
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"# Machine\n## Who I am, for calibration\nI prefer concise explanations.\n")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(destination.read_bytes(), supplied)

    def test_install_appends_personal_section_when_source_has_none(self):
        for index, ending in enumerate(("", "\n", "\n\n\n")):
            with self.subTest(ending=ending):
                home = self.new_home(f"identity-append-{index}-home")
                copied = self.copy_repo_without_local_machine_files(f"identity-append-{index}-repo")
                source = copied / "machines" / f"{TEST_MACHINE}.local.md"
                supplied = "# Machine\n- Updated engagement facts.\n\n## Notes\nSupplied notes."
                source.write_bytes((supplied + ending).encode("utf-8-sig"))
                destination = home / ".claude" / "local" / "machine.local.md"
                destination.parent.mkdir(parents=True)
                personal = "## Who I am, for calibration\nI prefer concise explanations.\n"
                destination.write_bytes(("# Machine\n- Previous facts.\n\n" + personal + "\n## Notes\nPrevious notes.\n").encode("utf-8-sig"))
                expected = (supplied + "\n\n" + personal + "\n").encode("utf-8")
                result = self.run_install(home, copied)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                self.assertEqual(destination.read_bytes(), expected)
                repeated = self.run_install(home, copied)
                self.assertEqual(repeated.returncode, 0, repeated.stderr or repeated.stdout)
                self.assertEqual(destination.read_bytes(), expected)
                self.assertIn(f"ACTION  {destination}  (unchanged)", repeated.stdout)

    def test_install_replaces_alternate_supplied_placeholder_with_personal_section(self):
        home = self.new_home("identity-alternate-source-home")
        copied = self.copy_repo_without_local_machine_files("identity-alternate-source-repo")
        source = copied / "machines" / f"{TEST_MACHINE}.local.md"
        supplied = "# Machine\n- Updated engagement facts.\n## Who I am, for calibration\nReplace this paragraph with your own words.\n\n## Notes\nSupplied notes.\n"
        source.write_bytes(supplied.encode("utf-8"))
        destination = home / ".claude" / "local" / "machine.local.md"
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"# Machine\n## Who I am, for calibration\nI prefer concise explanations.\n\n")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(destination.read_bytes(), supplied.replace("Replace this paragraph with your own words.", "I prefer concise explanations.").encode("utf-8"))

    def test_install_overwrites_alternate_destination_placeholder(self):
        home = self.new_home("identity-alternate-destination-home")
        copied = self.copy_repo_without_local_machine_files("identity-alternate-destination-repo")
        source = copied / "machines" / f"{TEST_MACHINE}.local.md"
        supplied = b"# Machine\n- Updated engagement facts.\n## Who I am, for calibration\nNot written yet.\n"
        source.write_bytes(supplied)
        destination = home / ".claude" / "local" / "machine.local.md"
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"# Machine\n## Who I am, for calibration\nReplace this paragraph with your own words.\n")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(destination.read_bytes(), supplied)

    def test_install_local_markdown_merge_fallbacks_and_section_boundaries(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        home = self.new_home("identity-boundaries-home")
        source = home / "source.md"
        destination = home / "destination.md"
        heading = "## Who I am, for calibration\n"
        supplied = "# Machine\n- Supplied facts.\n" + heading + "Not written yet.\n"
        for existing in (None, "# Machine\nNo section.\n", "# No local machine facts on this machine yet\n" + heading + "I prefer examples.\n"):
            with self.subTest(existing=existing):
                source.write_bytes(supplied.encode("utf-8"))
                if existing is not None:
                    destination.write_bytes(existing.encode("utf-8"))
                with contextlib.redirect_stdout(io.StringIO()):
                    installer.install_local_markdown(installer.Installer(home, REPO, False), source, destination)
                self.assertEqual(destination.read_bytes(), supplied.encode("utf-8"))
        personal = heading + "I prefer examples."
        destination.write_bytes(personal.encode("utf-8"))
        source.write_bytes((supplied + "## Notes\nKeep these.\n").encode("utf-8"))
        with contextlib.redirect_stdout(io.StringIO()):
            installer.install_local_markdown(installer.Installer(home, REPO, False), source, destination)
        self.assertEqual(destination.read_bytes(), ("# Machine\n- Supplied facts.\n" + personal + "\n## Notes\nKeep these.\n").encode("utf-8"))

    def test_install_refreshes_old_local_markdown_stub(self):
        home = self.new_home("identity-old-stub-home")
        copied = self.copy_repo_without_local_machine_files("identity-old-stub-repo")
        destination = home / ".claude" / "local" / "machine.local.md"
        destination.parent.mkdir(parents=True)
        old_stub = (
            "# No local machine facts on this machine yet "
            f"(machines/{TEST_MACHINE}.local.md in the harness install folder; write this file by hand, no install overwrites it).\n"
            "\n## Who I am, for calibration\n"
            "Replace this paragraph with two to four sentences about yourself.\n"
        ).encode("utf-8")
        destination.write_bytes(old_stub)
        result = self.run_install(home, repo=copied)
        self.assertEqual(result.returncode, 0, result.stderr)
        stub = destination.read_text(encoding="utf-8")
        self.assertIn("Not written yet. In Claude Code run /setup:", stub)
        self.assertNotIn("Replace this paragraph", stub)
        backups = list(destination.parent.glob("backup-*/.claude/local/machine.local.md"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), old_stub)

    def test_install_refuses_local_markdown_directory(self):
        home = self.new_home("identity-directory-home")
        copied = self.copy_repo_without_local_machine_files("identity-directory-repo")
        destination = home / ".claude" / "local" / "machine.local.md"
        destination.mkdir(parents=True)
        marker = destination / "keep.txt"
        marker.write_bytes(b"keep")
        result = self.run_install(home, repo=copied)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn(f"install refused: {destination}: must be a file", result.stdout)
        self.assertTrue(destination.is_dir())
        self.assertEqual(marker.read_bytes(), b"keep")
        self.assertFalse((destination.parent / "machine-name").exists())

    def test_install_reads_local_json_from_home_when_install_folder_has_none(self):
        home = self.new_home("home-local-json-home")
        copied = self.copy_repo_without_local_machine_files("home-local-json-repo")
        local_path = home / ".claude" / "local" / "machine.local.json"
        local_path.parent.mkdir(parents=True)
        local = {"gh_account": "someone", "gh_accounts": {"default": "someone", "~/projects": "other"}, "identities": {"default": "someone@example.invalid"}}
        local_path.write_text(json.dumps(local), encoding="utf-8")
        original = local_path.read_bytes()
        tracked = read_json_test(copied / "machines" / f"{TEST_MACHINE}.json")
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                result = self.run_install(home, repo=copied)
                self.assertEqual(result.returncode, 0, result.stderr)
                machine = read_json_test(home / ".claude" / "local" / "machine.json")
                self.assertEqual(machine["gh_account"], "someone")
                self.assertEqual(machine["gh_accounts"], local["gh_accounts"])
                self.assertEqual(machine["identities"]["default"], "someone@example.invalid")
                self.assertTrue(tracked.keys() <= machine.keys())
                self.assertEqual(machine["settings"], tracked["settings"])
                self.assertEqual(local_path.read_bytes(), original)

    def test_home_local_json_merges_over_install_folder_local_json(self):
        home = self.new_home("local-json-precedence-home")
        copied = self.copy_repo_without_local_machine_files("local-json-precedence-repo")
        local_path = home / ".claude" / "local" / "machine.local.json"
        local_path.parent.mkdir(parents=True)
        local_path.write_text(json.dumps({"gh_account": "someone", "identities": {"default": "someone@example.invalid"}}), encoding="utf-8")
        original = local_path.read_bytes()
        (copied / "machines" / f"{TEST_MACHINE}.local.json").write_text(
            json.dumps({"gh_account": "builder", "identities": {"project": "project@example.invalid"}}), encoding="utf-8"
        )
        result = self.run_install(home, repo=copied)
        self.assertEqual(result.returncode, 0, result.stderr)
        machine = read_json_test(home / ".claude" / "local" / "machine.json")
        self.assertEqual(machine["gh_account"], "someone")
        self.assertEqual(machine["identities"]["project"], "project@example.invalid")
        self.assertEqual(machine["identities"]["default"], "someone@example.invalid")
        note = f"note: {local_path} merged over machines/{TEST_MACHINE}.local.json"
        self.assertEqual(result.stdout.splitlines().count(note), 1)
        self.assertEqual(local_path.read_bytes(), original)

    def test_install_home_local_json_malformed_fails_clearly(self):
        home = self.new_home("home-local-json-malformed-home")
        copied = self.copy_repo_without_local_machine_files("home-local-json-malformed-repo")
        local_path = home / ".claude" / "local" / "machine.local.json"
        local_path.parent.mkdir(parents=True)
        local_path.write_text("{", encoding="utf-8")
        result = self.run_install(home, repo=copied)
        self.assertEqual(result.returncode, 2)
        self.assertIn(f"install refused: {local_path}:", result.stdout)
        self.assertNotIn("usage:", result.stdout + result.stderr)
        self.assertFalse((local_path.parent / "machine-name").exists())
        self.assertEqual(list(home.rglob("*")), [home / ".claude", local_path.parent, local_path])
        self.assertEqual(local_path.read_bytes(), b"{")

    def test_install_folder_local_json_malformed_refuses_before_writes(self):
        home = self.new_home("folder-local-json-malformed-home")
        copied = self.copy_repo_without_local_machine_files("folder-local-json-malformed-repo")
        local_path = copied / "machines" / f"{TEST_MACHINE}.local.json"
        local_path.write_text("{", encoding="utf-8")
        home_local = home / ".claude" / "local" / "machine.local.json"
        home_local.parent.mkdir(parents=True)
        home_local.write_text("{}", encoding="utf-8")
        result = self.run_install(home, repo=copied)
        self.assertEqual(result.returncode, 2)
        self.assertIn(f"install refused: {local_path}:", result.stdout)
        self.assertNotIn("usage:", result.stdout + result.stderr)
        self.assertEqual(list(home.rglob("*")), [home / ".claude", home_local.parent, home_local])

    def test_install_non_object_local_json_refuses_before_writes(self):
        for location in ("folder", "home"):
            for index, content in enumerate(("[]", '"text"', "null")):
                with self.subTest(location=location, content=content):
                    home = self.new_home(f"local-json-object-{location}-{index}-home")
                    copied = self.copy_repo_without_local_machine_files(f"local-json-object-{location}-{index}-repo")
                    local_path = (copied / "machines" / f"{TEST_MACHINE}.local.json" if location == "folder"
                                  else home / ".claude" / "local" / "machine.local.json")
                    local_path.parent.mkdir(parents=True, exist_ok=True)
                    local_path.write_text(content, encoding="utf-8")
                    before = sorted(home.rglob("*"))
                    result = self.run_install(home, repo=copied)
                    self.assertEqual(result.returncode, 2)
                    self.assertEqual(result.stdout, f"install refused: {local_path}: must be a JSON object\n")
                    self.assertNotIn("usage:", result.stdout + result.stderr)
                    self.assertEqual(sorted(home.rglob("*")), before)
                    self.assertEqual(local_path.read_text(encoding="utf-8"), content)

    def test_merge_backup_and_idempotence(self):
        home = self.new_home("merge-home")
        copied = self.copy_repo_without_local_machine_files("merge-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["delete"] = []
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        settings_path = home / ".claude" / "settings.json"
        settings_path.parent.mkdir(parents=True)
        seeded = {
            "foo": "preserved",
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": "custom-stop"}]}]
            },
            "permissions": {"allow": ["Bash(codex *)", "Custom(rule)"]},
            "autoMode": {"soft_deny": ["custom line"]},
        }
        settings_path.write_text(json.dumps(seeded), encoding="utf-8")
        first = self.run_install(home, copied)
        self.assertEqual(first.returncode, 0, first.stderr)
        settings = read_json_test(settings_path)
        self.assertEqual(settings["foo"], "preserved")
        self.assertEqual(settings["hooks"]["Stop"][:-1], seeded["hooks"]["Stop"])
        self.assertIn("turn_progress.py", settings["hooks"]["Stop"][-1]["hooks"][0]["command"])
        self.assertIn("Custom(rule)", settings["permissions"]["allow"])
        self.assertEqual(settings["permissions"]["allow"].count("Bash(codex *)"), 1)
        self.assertEqual(settings["autoMode"]["soft_deny"], ["custom line"])
        backups = list((home / ".claude" / "local").glob("backup-*"))
        self.assertEqual(len(backups), 1)

        before_bytes = settings_path.read_bytes()
        before_tree = sorted(
            path.relative_to(home).as_posix() for path in home.rglob("*")
        )
        second = self.run_install(home, copied)
        self.assertEqual(second.returncode, 0, second.stderr)
        after_tree = sorted(path.relative_to(home).as_posix() for path in home.rglob("*"))
        self.assertEqual(settings_path.read_bytes(), before_bytes)
        self.assertEqual(after_tree, before_tree)
        statuses = [line for line in second.stdout.splitlines() if line.startswith("ACTION")]
        self.assertTrue(statuses)
        allowed = (
            "  (unchanged)",
            "  (skipped)",
            "  (skipped (no ~/.codex/config.toml))",
            "  (skipped (codex/ is excluded for this machine))",
        )
        self.assertTrue(all(line.endswith(allowed) for line in statuses))
        self.assertEqual(len(list((home / ".claude" / "local").glob("backup-*"))), 1)

    def test_statusline_default_install_and_replacement(self):
        harness = {"type": "command", "command": "bash ~/.claude/statusline-command.sh", "padding": 0, "refreshInterval": 10}
        custom = {"command": "custom-status", "padding": 4, "refreshInterval": 13}
        for index, (flag, seeded) in enumerate(((None, None), (True, custom), (True, {**harness, "padding": 4}))):
            with self.subTest(flag=flag, seeded=seeded):
                home = self.new_home(f"statusline-default-{index}-home")
                copied = self.copy_repo_without_local_machine_files(f"statusline-default-{index}-repo")
                machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
                machine = read_json_test(machine_path)
                machine.pop("statusline", None)
                if flag is not None:
                    machine["statusline"] = flag
                machine_path.write_text(json.dumps(machine), encoding="utf-8")
                settings_path = home / ".claude" / "settings.json"
                if seeded is not None:
                    settings_path.parent.mkdir(parents=True)
                    settings_path.write_text(json.dumps({"statusLine": seeded}), encoding="utf-8")
                result = self.run_install(home, copied)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                self.assertEqual((home / ".claude" / "statusline-command.sh").read_bytes(), (copied / "claude" / "statusline-command.sh").read_bytes())
                self.assertEqual(read_json_test(settings_path)["statusLine"], custom if seeded == custom else harness)
                if seeded == custom:
                    self.assertIn(f"ACTION  {settings_path}  (statusLine kept (existing custom status line))", result.stdout)

    def test_progress_line_hooks_install_once_and_disable(self):
        home = self.new_home("progress-line-home")
        copied = self.copy_repo_without_local_machine_files("progress-line-repo")
        settings_path = home / ".claude" / "settings.json"
        rendered = settings_path.with_name("CLAUDE.md")
        settings_path.parent.mkdir()
        unrelated = {"hooks": [{"type": "command", "command": "custom-event"}]}
        stale = {"hooks": [{"type": "command", "command": "python old/turn_progress.py"}]}
        events = ("UserPromptSubmit", "Stop")
        settings_path.write_text(json.dumps({"hooks": {event: [stale, unrelated, stale] for event in (*events, "PostToolUse")}}), encoding="utf-8")
        env_key = "CLAUDE_CODE_DISABLE_TERMINAL_TITLE"
        for _ in range(2):
            result = self.run_install(home, copied)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            settings = read_json_test(settings_path)
            self.assertEqual(settings["statusLine"]["refreshInterval"], 10)
            self.assertIn("\n- Progress row:", rendered.read_text(encoding="utf-8"))
            for event in events:
                entries = settings["hooks"][event]
                self.assertEqual(len(entries), 2)
                self.assertEqual(entries[0], unrelated)
                self.assertIn("/.claude/hooks/turn_progress.py", entries[1]["hooks"][0]["command"])
            post = [entry for entry in settings["hooks"]["PostToolUse"] if "turn_progress.py" in json.dumps(entry)]
            self.assertEqual(post, [{"matcher": "Bash|PowerShell", "hooks": settings["hooks"]["Stop"][1]["hooks"]}])
            self.assertIn(unrelated, settings["hooks"]["PostToolUse"])
            self.assertEqual(settings["env"][env_key], "1")
        self.assertTrue((home / ".claude" / "hooks" / "turn_progress.py").is_file())

        local_path = home / ".claude" / "local" / "machine.local.json"
        local_path.write_text(json.dumps({"terminal_title": False}), encoding="utf-8")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        settings = read_json_test(settings_path)
        self.assertNotIn("turn_progress.py", json.dumps(settings["hooks"]["PostToolUse"]))
        self.assertNotIn(env_key, settings["env"])
        for event in events:
            self.assertIn("/.claude/hooks/turn_progress.py", settings["hooks"][event][1]["hooks"][0]["command"])

        local_path.write_text(json.dumps({"progress_line": False}), encoding="utf-8")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        settings = read_json_test(settings_path)
        self.assertNotIn("refreshInterval", settings["statusLine"])
        self.assertNotIn("\n- Progress row:", rendered.read_text(encoding="utf-8"))
        for event in events:
            self.assertEqual(settings["hooks"][event], [unrelated])
        self.assertNotIn("turn_progress.py", json.dumps(settings["hooks"]["PostToolUse"]))
        self.assertNotIn(env_key, settings["env"])

        settings["statusLine"]["refreshInterval"] = 17
        settings_path.write_text(json.dumps(settings), encoding="utf-8")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(read_json_test(settings_path)["statusLine"]["refreshInterval"], 17)

    def test_progress_line_preserves_hand_set_refresh_interval_across_installs(self):
        home = self.new_home("progress-refresh-home")
        copied = self.copy_repo_without_local_machine_files("progress-refresh-repo")
        settings_path = home / ".claude" / "settings.json"
        local_path = settings_path.parent / "local" / "machine.local.json"
        atomic_write_text(local_path, json.dumps({"progress_line": True}))
        statusline = {"type": "command", "command": "bash ~/.claude/statusline-command.sh", "padding": 0, "refreshInterval": 60}
        atomic_write_text(settings_path, json.dumps({"statusLine": statusline}))

        for _ in range(2):
            result = self.run_install(home, copied)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            self.assertEqual(read_json_test(settings_path)["statusLine"], statusline)

    def test_statusline_disable_removes_script_and_harness_setting(self):
        home = self.new_home("statusline-flip-home")
        copied = self.copy_repo_without_local_machine_files("statusline-flip-repo")
        first = self.run_install(home, copied)
        self.assertEqual(first.returncode, 0, first.stderr or first.stdout)
        destination = home / ".claude" / "statusline-command.sh"
        self.assertTrue(destination.is_file())
        local_path = home / ".claude" / "local" / "machine.local.json"
        local_path.write_text(json.dumps({"statusline": False}), encoding="utf-8")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertFalse(destination.exists())
        settings = read_json_test(home / ".claude" / "settings.json")
        self.assertNotIn("statusLine", settings)
        for event in ("UserPromptSubmit", "Stop"):
            self.assertFalse(settings["hooks"].get(event))
        self.assertIn(f"ACTION  {destination}  (removed (statusline false))", result.stdout)

    def test_statusline_disable_preserves_foreign_setting(self):
        home = self.new_home("statusline-flip-custom-home")
        copied = self.copy_repo_without_local_machine_files("statusline-flip-custom-repo")
        first = self.run_install(home, copied)
        self.assertEqual(first.returncode, 0, first.stderr or first.stdout)
        settings_path = home / ".claude" / "settings.json"
        settings = read_json_test(settings_path)
        custom = {"command": "custom-status", "padding": 4}
        settings["statusLine"] = custom
        settings_path.write_text(json.dumps(settings), encoding="utf-8")
        local_path = home / ".claude" / "local" / "machine.local.json"
        local_path.write_text(json.dumps({"statusline": False}), encoding="utf-8")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertFalse((home / ".claude" / "statusline-command.sh").exists())
        self.assertEqual(read_json_test(settings_path)["statusLine"], custom)

    def test_statusline_disable_dry_run_preserves_script_and_settings(self):
        home = self.new_home("statusline-flip-dry-run-home")
        copied = self.copy_repo_without_local_machine_files("statusline-flip-dry-run-repo")
        first = self.run_install(home, copied)
        self.assertEqual(first.returncode, 0, first.stderr or first.stdout)
        destination = home / ".claude" / "statusline-command.sh"
        original_script = destination.read_bytes()
        settings_path = home / ".claude" / "settings.json"
        original_settings = settings_path.read_bytes()
        local_path = home / ".claude" / "local" / "machine.local.json"
        local_path.write_text(json.dumps({"statusline": False}), encoding="utf-8")
        result = self.run_install(home, copied, extra=["--dry-run"])
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn(f"ACTION  {destination}  (would remove)", result.stdout)
        self.assertEqual(destination.read_bytes(), original_script)
        self.assertEqual(settings_path.read_bytes(), original_settings)

    def test_statusline_missing_source_preserves_harness_setting(self):
        home = self.new_home("statusline-missing-harness-home")
        copied = self.copy_repo_without_local_machine_files("statusline-missing-harness-repo")
        first = self.run_install(home, copied)
        self.assertEqual(first.returncode, 0, first.stderr or first.stdout)
        settings_path = home / ".claude" / "settings.json"
        harness = read_json_test(settings_path)["statusLine"]
        (copied / "claude" / "statusline-command.sh").unlink()
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(read_json_test(settings_path)["statusLine"], harness)
        self.assertTrue((home / ".claude" / "statusline-command.sh").is_file())

    def test_statusline_second_install_is_unchanged(self):
        home = self.new_home("statusline-repeat-home")
        copied = self.copy_repo_without_local_machine_files("statusline-repeat-repo")
        first = self.run_install(home, copied)
        self.assertEqual(first.returncode, 0, first.stderr or first.stdout)
        second = self.run_install(home, copied)
        self.assertEqual(second.returncode, 0, second.stderr or second.stdout)
        destination = home / ".claude" / "statusline-command.sh"
        self.assertIn(f"ACTION  {destination}  (unchanged)", second.stdout)

    def test_statusline_false_preserves_existing_setting(self):
        for present in (False, True):
            with self.subTest(present=present):
                home = self.new_home(f"statusline-disabled-{present}-home")
                copied = self.copy_repo_without_local_machine_files(f"statusline-disabled-{present}-repo")
                machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
                machine = read_json_test(machine_path)
                machine["statusline"] = False
                machine_path.write_text(json.dumps(machine), encoding="utf-8")
                settings_path = home / ".claude" / "settings.json"
                settings_path.parent.mkdir(parents=True)
                foreign = {"type": "command", "command": "custom-status", "padding": 4}
                settings_path.write_text(json.dumps({"statusLine": foreign} if present else {}), encoding="utf-8")
                result = self.run_install(home, copied)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                settings = read_json_test(settings_path)
                self.assertEqual("statusLine" in settings, present)
                if present:
                    self.assertEqual(settings["statusLine"], foreign)
                self.assertFalse((home / ".claude" / "statusline-command.sh").exists())
                self.assertNotIn("statusline-command.sh", result.stdout)

    def test_statusline_invalid_flag_refuses_install_before_writes(self):
        for location in ("tracked", "folder", "home"):
            with self.subTest(location=location):
                home = self.new_home(f"statusline-invalid-{location}-home")
                copied = self.copy_repo_without_local_machine_files(f"statusline-invalid-{location}-repo")
                path = copied / "machines" / f"{TEST_MACHINE}.json"
                if location == "folder":
                    path = path.with_name(f"{TEST_MACHINE}.local.json")
                elif location == "home":
                    path = home / ".claude" / "local" / "machine.local.json"
                machine = read_json_test(path) if path.is_file() else {}
                machine["statusline"] = "yes"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(machine), encoding="utf-8")
                before = sorted(home.rglob("*"))
                result = self.run_install(home, copied)
                self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                self.assertEqual(result.stdout, f"install refused: {path}: statusline must be true or false\n")
                self.assertEqual(sorted(home.rglob("*")), before)
                self.assertNotIn("ACTION ", result.stdout)

    def copy_codex_effort_repo(self, name):
        copied = self.copy_repo_without_local_machine_files(name)
        path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(path)
        machine.pop("codex_model", None)
        machine.pop("codex_effort", None)
        machine.pop("claude_effort", None)
        path.write_text(json.dumps(machine), encoding="utf-8")
        return copied

    @contextlib.contextmanager
    def codex_config_fixture(self, name, original, dry_run=False):
        home = self.new_home(f"codex-{name}-home")
        config = home / ".codex" / "config.toml"
        config.parent.mkdir()
        config.write_bytes(original)
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        installer = module.Installer(home, REPO, dry_run)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            yield module, installer, config, output

    def test_codex_model_preserves_other_bytes(self):
        for index, original in enumerate((
            b'model = "gpt-6-astra"\nmodel_reasoning_effort = "high"\n# keep\n[profile]\nmodel = "nested"',
            b"\xef\xbb\xbf# keep\r\nmodel\t= 'gpt-6-astra'  # keep\r\n[profile]\r\nmodel = 'nested'\r\n",
            b'model = "gpt-6-astra"',
        )):
            with self.subTest(index=index), self.codex_config_fixture(f"model-bytes-{index}", original) as (module, installer, config, output):
                module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": None})
                self.assertEqual(config.read_bytes(), original.replace(b"gpt-6-astra", b"gpt-6.1-sol"))
                self.assertEqual(output.getvalue(), f"ACTION  {config}  (written)\n")
                self.assertEqual((installer.backup_root / ".codex/config.toml").read_bytes(), original)

    def test_codex_model_already_set_is_unchanged(self):
        original = b"\xef\xbb\xbfmodel  = 'gpt-6.1-sol' # keep\r\n"
        with self.codex_config_fixture("model-unchanged", original) as (module, installer, config, output):
            module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": None})
            self.assertEqual(config.read_bytes(), original)
            self.assertEqual(output.getvalue(), f"ACTION  {config}  (unchanged)\n")
            self.assertIsNone(installer.backup_root)

    def test_codex_model_catalog_reports_membership_after_config(self):
        copied = self.copy_repo_without_local_machine_files("codex-catalog-repo")
        models = [{"slug": "gpt-6.2-sol", "description": "\u00e9 \u0101"}, {"slug": "gpt-6-luna"}]
        metadata = {"client_version": "0.171.0", "fetched_at": "2026-12-01T10:00:00Z"}
        cases = (
            ("listed", {**metadata, "models": models}, b'model = "gpt-6.2-sol"\nmodel_reasoning_effort = "high"\n',
             "unchanged", "codex_model gpt-6.2-sol is in this login's model list (Codex CLI 0.171.0)"),
            ("unlisted", {**metadata, "models": models[1:]}, None, "skipped (no ~/.codex/config.toml)",
             "warning: codex_model gpt-6.2-sol is not in this login's model list (1 models, cache from Codex CLI 0.171.0, fetched 2026-12-01T10:00:00Z); set codex_model in machine.local.json"),
            ("no-metadata", {"models": []}, b"[broken", "skipped (config.toml did not parse)",
             "warning: codex_model gpt-6.2-sol is not in this login's model list (0 models, cache from Codex CLI unknown, fetched unknown); set codex_model in machine.local.json"),
            ("no-cache", None, None, "skipped (no ~/.codex/config.toml)", None),
        )
        for name, catalog, original, config_status, cache_status in cases:
            with self.subTest(name=name):
                home = self.new_home(f"codex-catalog-{name}-home")
                local = home / ".claude" / "local" / "machine.local.json"
                local.parent.mkdir(parents=True)
                local.write_text(json.dumps({"codex_model": "gpt-6.2-sol", "codex_effort": "high"}), encoding="utf-8")
                config = home / ".codex" / "config.toml"
                cache = config.with_name("models_cache.json")
                config.parent.mkdir()
                if original is not None:
                    config.write_bytes(original)
                if catalog is not None:
                    cache.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
                before = {path: path.read_bytes() for path in (config, cache) if path.is_file()}

                result = self.run_install(home, copied)

                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                expected = [f"ACTION  {config}  ({config_status})"]
                if cache_status is not None:
                    expected.append(f"ACTION  {cache}  ({cache_status})")
                self.assertEqual([line for line in result.stdout.splitlines() if str(config) in line or str(cache) in line], expected)
                self.assertEqual({path: path.read_bytes() for path in (config, cache) if path.is_file()}, before)

    def test_codex_model_catalog_skips_unreadable_or_malformed_cache(self):
        copied = self.copy_repo_without_local_machine_files("codex-catalog-malformed-repo")
        for name, original in (
            ("utf8", b'{"models": [], "description": "\xff"}'),
            ("json", b"{"),
            ("root", b"[]"),
            ("models", b'{"models": {}}'),
            ("slug", b'{"models": [{"slug": 1}]}'),
            ("unreadable", None),
        ):
            with self.subTest(name=name):
                home = self.new_home(f"codex-catalog-{name}-home")
                local = home / ".claude" / "local" / "machine.local.json"
                local.parent.mkdir(parents=True)
                local.write_text(json.dumps({"codex_model": "gpt-6.2-sol"}), encoding="utf-8")
                cache = home / ".codex" / "models_cache.json"
                cache.parent.mkdir()
                if original is None:
                    cache.mkdir()
                else:
                    cache.write_bytes(original)

                result = self.run_install(home, copied)

                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                self.assertEqual([line for line in result.stdout.splitlines() if str(cache) in line], [
                    f"ACTION  {cache}  (skipped (models cache did not parse))",
                ])
                if original is None:
                    self.assertTrue(cache.is_dir())
                else:
                    self.assertEqual(cache.read_bytes(), original)

    def test_codex_model_absent_is_inserted_first(self):
        for index, (original, expected) in enumerate((
            (b'model_reasoning_effort = "high"\n# keep\n', b'model = "gpt-6.1-sol"\nmodel_reasoning_effort = "high"\n# keep\n'),
            (b'\xef\xbb\xbf# keep\r\nmodel_reasoning_effort = "high"\r\n', b'\xef\xbb\xbfmodel = "gpt-6.1-sol"\r\n# keep\r\nmodel_reasoning_effort = "high"\r\n'),
            (b'# keep\n[profile]\nkeep = true', b'model = "gpt-6.1-sol"\n# keep\n[profile]\nkeep = true'),
            (b'notes = """\nkeep\n"""\n', b'model = "gpt-6.1-sol"\nnotes = """\nkeep\n"""\n'),
            (b'model_reasoning_effort = "high"', b'model = "gpt-6.1-sol"\nmodel_reasoning_effort = "high"'),
            (b'', b'model = "gpt-6.1-sol"\n'),
        )):
            with self.subTest(index=index), self.codex_config_fixture(f"model-insert-{index}", original) as (module, installer, config, output):
                module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": None})
                self.assertEqual(config.read_bytes(), expected)
                self.assertEqual(output.getvalue(), f"ACTION  {config}  (written)\n")

    def test_codex_model_and_effort_absent_are_inserted_in_order(self):
        original = b"\xef\xbb\xbf# keep\r\n[profile]\r\nkeep = true"
        with self.codex_config_fixture("model-effort-insert", original) as (module, installer, config, output):
            module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": "high"})
            self.assertEqual(config.read_bytes(), b'\xef\xbb\xbfmodel = "gpt-6.1-sol"\r\nmodel_reasoning_effort = "high"\r\n' + original[3:])
            self.assertEqual(output.getvalue().splitlines(), [f"ACTION  {config}  (written)"])

    def assert_codex_model_skipped(self, name, original, reason):
        with self.codex_config_fixture(f"model-skip-{name}", original) as (module, installer, config, output):
            module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": None})
            self.assertEqual(config.read_bytes(), original)
            self.assertEqual(output.getvalue(), f"ACTION  {config}  (skipped ({reason}))\n")
            self.assertIsNone(installer.backup_root)

    def test_codex_model_indented_key_is_skipped(self):
        self.assert_codex_model_skipped("indented", b'  model = "gpt-6-astra"\n',
                                       "model present in a form the installer does not rewrite")

    def test_codex_model_quoted_key_is_skipped(self):
        for index, original in enumerate((b'"model" = "gpt-6-astra"\n', b"'model' = 'gpt-6-astra'\n")):
            with self.subTest(index=index):
                self.assert_codex_model_skipped(f"quoted-{index}", original,
                                               "model present in a form the installer does not rewrite")

    def test_codex_model_in_table_does_not_block_top_level_insertion(self):
        for index, original in enumerate((
            b'[profiles.fast]\nmodel = "x"\n',
            b'[profile]\nmodel = "gpt-6-astra"\n',
            b'profile = { model = "gpt-6-astra" }\n',
            b'[[profiles]]\nmodel = "gpt-6-astra"\n',
            b'profile.nested.model = "gpt-6-astra"\n',
        )):
            with self.subTest(index=index), self.codex_config_fixture(f"model-table-{index}", original) as (module, installer, config, output):
                module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": None})
                self.assertEqual(config.read_bytes(), b'model = "gpt-6.1-sol"\n' + original)
                self.assertEqual(output.getvalue(), f"ACTION  {config}  (written)\n")

    def test_codex_model_after_multiline_string_is_skipped(self):
        for index, original in enumerate((
            b'notes = """\n[Rules]\nkeep\n"""\nmodel = "gpt-6-astra"\n',
            b'notes = """\nkeep\n"""\nmodel = "gpt-6-astra"\n',
            b"notes = '''\nkeep\n'''\nmodel = 'gpt-6-astra'\n",
            b'notes = """\nmodel = "inside string"\n"""\nmodel = "gpt-6-astra"\n',
        )):
            with self.subTest(index=index):
                self.assert_codex_model_skipped(f"multiline-{index}", original,
                                               "model present in a form the installer does not rewrite")

    def test_codex_model_triple_quotes_in_comments_or_single_line_strings_allow_rewrite(self):
        for index, prefix in enumerate((b'# """\n', b"# '''\n", b"notes = \"'''\"\n", b"notes = '\"\"\"'\n")):
            original = prefix + b'model = "gpt-6-astra"\nmodel_reasoning_effort = "medium"\n'
            with self.subTest(index=index), self.codex_config_fixture(f"model-comment-quotes-{index}", original) as (module, installer, config, output):
                module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": "high"})
                self.assertEqual(config.read_bytes(), original.replace(b"gpt-6-astra", b"gpt-6.1-sol").replace(b'"medium"', b'"high"'))
                self.assertEqual(output.getvalue(), f"ACTION  {config}  (written)\n")

    def test_codex_multiline_key_values_do_not_expose_partial_assignments(self):
        import tomllib
        for key, desired, original, inserted in (
            ("model", "gpt-6-astra", b'model = """gpt-6-astra"""\n# keep\n', b'model_reasoning_effort = "high"\n'),
            ("model_reasoning_effort", "medium", b'model_reasoning_effort = """medium"""\n# keep\n', b'model = "gpt-6.1-sol"\n'),
        ):
            with self.subTest(key=key), self.codex_config_fixture(f"multiline-value-{key}", original) as (module, installer, config, output):
                module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": "high"})
                self.assertEqual(config.read_bytes(), inserted + original)
                self.assertEqual(tomllib.loads(config.read_bytes().decode("utf-8"))[key], desired)
                self.assertEqual(output.getvalue().splitlines(), [
                    f"ACTION  {config}  (skipped ({key} present in a form the installer does not rewrite))",
                    f"ACTION  {config}  (written)",
                ])

    def test_codex_model_invalid_toml_is_skipped(self):
        for index, original in enumerate((b'model = "gpt-6-astra"\n[broken', b'model = "old"\nmodel = "duplicate"\n', b'model = "\xff"\n')):
            with self.subTest(index=index):
                self.assert_codex_model_skipped(f"invalid-{index}", original, "config.toml did not parse")

    def test_codex_model_unrecognised_value_is_skipped(self):
        self.assert_codex_model_skipped("numeric", b'model = 123\n',
                                       "model present in a form the installer does not rewrite")

    def test_codex_model_absent_or_null_machine_value_prints_nothing(self):
        original = b'model = "gpt-6-astra"\nmodel_reasoning_effort = "medium"\n'
        for index, machine in enumerate(({"codex_effort": None}, {"codex_model": None, "codex_effort": None})):
            with self.subTest(index=index), self.codex_config_fixture(f"model-disabled-{index}", original) as (module, installer, config, output):
                module.install_codex_effort(installer, machine)
                self.assertEqual(config.read_bytes(), original)
                self.assertEqual(output.getvalue(), "")
                self.assertIsNone(installer.backup_root)

    def test_codex_model_and_effort_change_in_one_write(self):
        original = b'\xef\xbb\xbfmodel = "gpt-6-astra" # keep\r\nmodel_reasoning_effort = "medium"\r\n[profile]\r\nkeep = true'
        with self.codex_config_fixture("model-effort-write", original) as (module, installer, config, output):
            with mock.patch.object(installer, "write_bytes", wraps=installer.write_bytes) as writer:
                module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": "high"})
            expected = original.replace(b"gpt-6-astra", b"gpt-6.1-sol").replace(b'"medium"', b'"high"')
            writer.assert_called_once_with(config, expected)
            self.assertEqual(config.read_bytes(), expected)
            self.assertEqual(output.getvalue().splitlines(), [f"ACTION  {config}  (written)"])
            self.assertEqual((installer.backup_root / ".codex/config.toml").read_bytes(), original)

    def test_codex_model_and_effort_unchanged_report_once(self):
        original = b'model = "gpt-6.1-sol"\nmodel_reasoning_effort = "high"\n'
        with self.codex_config_fixture("model-effort-unchanged", original) as (module, installer, config, output):
            module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": "high"})
            self.assertEqual(config.read_bytes(), original)
            self.assertEqual(output.getvalue(), f"ACTION  {config}  (unchanged)\n")

    def test_codex_model_and_effort_missing_file_report_once(self):
        home = self.new_home("codex-model-effort-missing-home")
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        installer = module.Installer(home, REPO, False)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": "high"})
        config = home / ".codex/config.toml"
        self.assertFalse(config.exists())
        self.assertEqual(output.getvalue(), f"ACTION  {config}  (skipped (no ~/.codex/config.toml))\n")

    def test_codex_model_dry_run_writes_nothing(self):
        original = b'model = "gpt-6-astra"\r\n# keep\r\n'
        with self.codex_config_fixture("model-dry", original, dry_run=True) as (module, installer, config, output):
            before = sorted(installer.home.rglob("*"))
            module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": None})
            self.assertEqual(config.read_bytes(), original)
            self.assertEqual(sorted(installer.home.rglob("*")), before)
            self.assertEqual(output.getvalue(), f"ACTION  {config}  (would write)\n")

    def test_codex_model_and_effort_dry_run_writes_nothing(self):
        original = b'model = "gpt-6-astra"\r\nmodel_reasoning_effort = "medium"\r\n'
        with self.codex_config_fixture("model-effort-dry", original, dry_run=True) as (module, installer, config, output):
            before = sorted(installer.home.rglob("*"))
            module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": "high"})
            self.assertEqual(config.read_bytes(), original)
            self.assertEqual(sorted(installer.home.rglob("*")), before)
            self.assertEqual(output.getvalue().splitlines(), [f"ACTION  {config}  (would write)"])

    def test_codex_model_without_tomllib_skips_insertion(self):
        original = b'model_reasoning_effort = "high"\n# \xff\n'
        with self.codex_config_fixture("model-no-tomllib", original) as (module, installer, config, output):
            with mock.patch.dict(sys.modules, {"tomllib": None}):
                module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": None})
            self.assertEqual(config.read_bytes(), original)
            self.assertEqual(output.getvalue(), f"ACTION  {config}  (skipped (no tomllib to confirm the key is absent))\n")

    def test_codex_model_without_tomllib_replaces_recognised_key(self):
        original = b'model = "gpt-6-astra" # keep\r\n# \xff\r\n'
        with self.codex_config_fixture("model-no-tomllib-replace", original) as (module, installer, config, output):
            with mock.patch.dict(sys.modules, {"tomllib": None}):
                module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": None})
            self.assertEqual(config.read_bytes(), original.replace(b"gpt-6-astra", b"gpt-6.1-sol"))
            self.assertEqual(output.getvalue(), f"ACTION  {config}  (written)\n")

    def test_codex_model_skip_does_not_block_effort(self):
        original = b'  model = "gpt-6-astra"\nmodel_reasoning_effort = "medium"\n'
        with self.codex_config_fixture("model-skip-effort-write", original) as (module, installer, config, output):
            module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": "high"})
            self.assertEqual(config.read_bytes(), original.replace(b'"medium"', b'"high"'))
            self.assertEqual(output.getvalue().splitlines(), [
                f"ACTION  {config}  (skipped (model present in a form the installer does not rewrite))",
                f"ACTION  {config}  (written)",
            ])

    def test_codex_model_write_omits_unchanged_effort_action(self):
        original = b'model = "gpt-6-astra"\nmodel_reasoning_effort = "high"\n'
        with self.codex_config_fixture("model-write-effort-unchanged", original) as (module, installer, config, output):
            module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": "high"})
            self.assertEqual(config.read_bytes(), original.replace(b"gpt-6-astra", b"gpt-6.1-sol"))
            self.assertEqual(output.getvalue().splitlines(), [f"ACTION  {config}  (written)"])

    def test_codex_model_skipped_and_effort_unchanged_report_only_skip(self):
        original = b'  model = "gpt-6-astra"\nmodel_reasoning_effort = "high"\n'
        with self.codex_config_fixture("model-skipped-effort-unchanged", original) as (module, installer, config, output):
            with mock.patch.object(installer, "write_bytes", wraps=installer.write_bytes) as writer:
                module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": "high"})
            writer.assert_not_called()
            self.assertEqual(config.read_bytes(), original)
            self.assertEqual(output.getvalue(), f"ACTION  {config}  (skipped (model present in a form the installer does not rewrite))\n")

    def test_codex_model_changed_and_effort_skipped_report_skip_before_write(self):
        original = b'model = "gpt-6-astra"\n  model_reasoning_effort = "medium"\n'
        for dry_run in (False, True):
            with self.subTest(dry_run=dry_run), self.codex_config_fixture(f"model-write-effort-skipped-{dry_run}", original, dry_run=dry_run) as (module, installer, config, output):
                with mock.patch.object(installer, "write_bytes", wraps=installer.write_bytes) as writer:
                    module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": "high"})
                expected = original.replace(b"gpt-6-astra", b"gpt-6.1-sol")
                writer.assert_called_once_with(config, expected)
                self.assertEqual(config.read_bytes(), original if dry_run else expected)
                status = "would write" if dry_run else "written"
                self.assertEqual(output.getvalue().splitlines(), [
                    f"ACTION  {config}  (skipped (model_reasoning_effort present in a form the installer does not rewrite))",
                    f"ACTION  {config}  ({status})",
                ])

    def test_codex_model_and_effort_skips_are_reported_in_key_order(self):
        original = b'  model = "gpt-6-astra"\n  model_reasoning_effort = "medium"\n'
        with self.codex_config_fixture("model-effort-skipped", original) as (module, installer, config, output):
            with mock.patch.object(installer, "write_bytes", wraps=installer.write_bytes) as writer:
                module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": "high"})
            writer.assert_not_called()
            self.assertEqual(config.read_bytes(), original)
            self.assertEqual(output.getvalue().splitlines(), [
                f"ACTION  {config}  (skipped (model present in a form the installer does not rewrite))",
                f"ACTION  {config}  (skipped (model_reasoning_effort present in a form the installer does not rewrite))",
            ])

    def test_codex_model_and_effort_parse_failure_is_reported_once(self):
        original = b'model = "gpt-6-astra"\nmodel_reasoning_effort = "medium"\n[broken'
        with self.codex_config_fixture("model-effort-parse-failure", original) as (module, installer, config, output):
            with mock.patch.object(installer, "write_bytes", wraps=installer.write_bytes) as writer:
                module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": "high"})
            writer.assert_not_called()
            self.assertEqual(config.read_bytes(), original)
            self.assertEqual(output.getvalue(), f"ACTION  {config}  (skipped (config.toml did not parse))\n")

    def test_codex_model_and_effort_parse_once(self):
        import tomllib
        original = b'model = "gpt-6-astra"\nmodel_reasoning_effort = "medium"\n'
        with self.codex_config_fixture("model-effort-parse-once", original) as (module, installer, config, output):
            with mock.patch.object(tomllib, "loads", wraps=tomllib.loads) as parser:
                module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": "high"})
            parser.assert_called_once_with(original.decode("utf-8-sig"))
            self.assertEqual(config.read_bytes(), original.replace(b"gpt-6-astra", b"gpt-6.1-sol").replace(b'"medium"', b'"high"'))
            self.assertEqual(output.getvalue(), f"ACTION  {config}  (written)\n")

    def test_codex_model_failed_write_does_not_drop_effort_skip_or_print_written(self):
        original = b'model = "gpt-6-astra"\n  model_reasoning_effort = "medium"\n'
        with self.codex_config_fixture("model-write-false-effort-skipped", original) as (module, installer, config, output):
            with mock.patch.object(installer, "write_bytes", return_value=False) as writer:
                module.install_codex_effort(installer, {"codex_model": "gpt-6.1-sol", "codex_effort": "high"})
            writer.assert_called_once_with(config, original.replace(b"gpt-6-astra", b"gpt-6.1-sol"))
            self.assertEqual(config.read_bytes(), original)
            self.assertEqual(output.getvalue(), f"ACTION  {config}  (skipped (model_reasoning_effort present in a form the installer does not rewrite))\n")

    def test_codex_model_and_effort_use_merged_machine_json(self):
        copied = self.copy_repo_without_local_machine_files("model-merged-repo")
        home = self.new_home("model-merged-home")
        local = home / ".claude/local/machine.local.json"
        local.parent.mkdir(parents=True)
        local.write_text(json.dumps({"codex_model": "gpt-6-astra", "codex_effort": "low"}), encoding="utf-8")
        config = home / ".codex/config.toml"
        config.parent.mkdir()
        original = b'model = "gpt-6.1-sol" # keep\r\nmodel_reasoning_effort = "medium"\r\n[profile]\r\nkeep = true'
        config.write_bytes(original)
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(config.read_bytes(), original.replace(b"gpt-6.1-sol", b"gpt-6-astra").replace(b'"medium"', b'"low"'))
        self.assertEqual([line for line in result.stdout.splitlines() if line.startswith(f"ACTION  {config}  ")], [f"ACTION  {config}  (written)"])
        backups = list((home / ".claude/local").glob("backup-*/.codex/config.toml"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original)

    def test_codex_model_absent_or_null_machine_json_leaves_model_untouched(self):
        copied = self.copy_codex_effort_repo("model-disabled-repo")
        original = b'model = "gpt-6-astra"\nmodel_reasoning_effort = "high"\n'
        for index, override in enumerate(({}, {"codex_model": None})):
            with self.subTest(index=index):
                home = self.new_home(f"model-disabled-json-{index}-home")
                local = home / ".claude/local/machine.local.json"
                local.parent.mkdir(parents=True)
                local.write_text(json.dumps(override), encoding="utf-8")
                config = home / ".codex/config.toml"
                config.parent.mkdir()
                config.write_bytes(original)
                result = self.run_install(home, copied)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                self.assertEqual(config.read_bytes(), original)
                self.assertEqual([line for line in result.stdout.splitlines() if line.startswith(f"ACTION  {config}  ")], [f"ACTION  {config}  (unchanged)"])

    def test_codex_model_values_are_toml_safe(self):
        import tomllib
        for index, (original, desired) in enumerate((
            (b'model = "old"\n', 'test"model\\value\n\x7f'),
            (b'', 'test"model\\value\n\x7f'),
            (b'model = "old"\n', "test" + "".join(chr(codepoint) for codepoint in range(32)) + "\x7f\u00e9"),
            (b"model = 'old'\n", 'test\\model'),
        )):
            with self.subTest(index=index), self.codex_config_fixture(f"model-safe-{index}", original) as (module, installer, config, output):
                module.install_codex_effort(installer, {"codex_model": desired, "codex_effort": None})
                parsed = tomllib.loads(config.read_bytes().decode("utf-8-sig"))
                self.assertEqual(parsed["model"], desired)
                self.assertEqual(output.getvalue(), f"ACTION  {config}  (written)\n")

    def test_codex_model_unsafe_literal_value_is_skipped(self):
        original = b"model = 'old'\n"
        for index, desired in enumerate(("test'model", "test\nmodel", "test\x7fmodel")):
            with self.subTest(index=index), self.codex_config_fixture(f"model-unsafe-{index}", original) as (module, installer, config, output):
                module.install_codex_effort(installer, {"codex_model": desired, "codex_effort": None})
                self.assertEqual(config.read_bytes(), original)
                self.assertEqual(output.getvalue(), f"ACTION  {config}  (skipped (model present in a form the installer does not rewrite))\n")

    def test_codex_effort_preserves_other_bytes(self):
        copied = self.copy_codex_effort_repo("effort-bytes-repo")
        for index, (original, expected) in enumerate((
            (b'\xef\xbb\xbfmodel = "test"\r\nmodel_reasoning_effort = "medium"\r\n# keep\r\n[profile]\r\nmodel_reasoning_effort = "high"\r\n',
             b'\xef\xbb\xbfmodel = "test"\r\nmodel_reasoning_effort = "high"\r\n# keep\r\n[profile]\r\nmodel_reasoning_effort = "high"\r\n'),
            (b'model = "test"\n# keep\n[profile]\nmodel_reasoning_effort = "high"',
             b'model = "test"\nmodel_reasoning_effort = "high"\n# keep\n[profile]\nmodel_reasoning_effort = "high"'),
            (b'\xef\xbb\xbf# keep\r\n[profile]\r\nmodel = "test"\r\n',
             b'\xef\xbb\xbfmodel_reasoning_effort = "high"\r\n# keep\r\n[profile]\r\nmodel = "test"\r\n'),
            (b'model = "test"', b'model = "test"\nmodel_reasoning_effort = "high"\n'),
            (b'', b'model_reasoning_effort = "high"\n'),
        )):
            with self.subTest(index=index):
                home = self.new_home(f"effort-bytes-{index}-home")
                config = home / ".codex" / "config.toml"
                config.parent.mkdir()
                config.write_bytes(original)
                result = self.run_install(home, copied)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                self.assertEqual(config.read_bytes(), expected)
                self.assertIn(f"ACTION  {config}  (written)", result.stdout)
                backups = list((home / ".claude" / "local").glob("backup-*/.codex/config.toml"))
                self.assertEqual(len(backups), 1)
                self.assertEqual(backups[0].read_bytes(), original)

    def test_effort_explicit_values_preserve_other_model_settings(self):
        home = self.new_home("effort-explicit-home")
        copied = self.copy_codex_effort_repo("effort-explicit-repo")
        local = home / ".claude" / "local" / "machine.local.json"
        local.parent.mkdir(parents=True)
        local.write_text(json.dumps({"codex_effort": "low", "claude_effort": {"claude-fable-5-1": "high"}}), encoding="utf-8")
        settings_path = home / ".claude" / "settings.json"
        settings_path.write_text(json.dumps({"modelSettings": {
            "claude-fable-5-1": {"effortLevel": "low", "keep": True},
            "claude-opus-5-5": {"effortLevel": "high", "keep": "value"},
        }}), encoding="utf-8")
        config = home / ".codex" / "config.toml"
        config.parent.mkdir()
        config.write_bytes(b'model_reasoning_effort = "high"\n')
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(config.read_bytes(), b'model_reasoning_effort = "low"\n')
        self.assertEqual(read_json_test(settings_path)["modelSettings"], {
            "claude-fable-5-1": {"effortLevel": "high", "keep": True},
            "claude-opus-5-5": {"effortLevel": "high", "keep": "value"},
        })

    def test_effort_invalid_values_refuse_before_writes(self):
        copied = self.copy_repo_without_local_machine_files("effort-invalid-repo")
        cases = (("codex_effort", "max"), ("codex_effort", []), ("claude_effort", "high"),
                 ("claude_effort", {"model": "max"}), ("claude_effort", {"model": None}),
                 ("claude_effort", {"model": []}))
        for index, (key, value) in enumerate(cases):
            with self.subTest(key=key, value=value):
                home = self.new_home(f"effort-invalid-{index}-home")
                local = home / ".claude" / "local" / "machine.local.json"
                local.parent.mkdir(parents=True)
                local.write_text(json.dumps({key: value}), encoding="utf-8")
                before = {str(path.relative_to(home)): path.read_bytes() for path in home.rglob("*") if path.is_file()}
                paths = sorted(home.rglob("*"))
                result = self.run_install(home, copied)
                self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                self.assertIn(key, result.stdout)
                for allowed in ("low", "medium", "high", "xhigh"):
                    self.assertIn(allowed, result.stdout)
                self.assertNotIn("ACTION ", result.stdout)
                self.assertEqual(sorted(home.rglob("*")), paths)
                self.assertEqual({str(path.relative_to(home)): path.read_bytes() for path in home.rglob("*") if path.is_file()}, before)

    def test_muse_effort_invalid_values_refused(self):
        copied = self.copy_repo_without_local_machine_files("muse-effort-invalid-repo")
        for index, value in enumerate(("ultra", "", [], {}, 123, False)):
            with self.subTest(value=value):
                home = self.new_home(f"muse-effort-invalid-{index}-home")
                local = home / ".claude" / "local" / "machine.local.json"
                local.parent.mkdir(parents=True)
                local.write_text(json.dumps({"muse_effort": value}), encoding="utf-8")
                before = {str(path.relative_to(home)): path.read_bytes() for path in home.rglob("*") if path.is_file()}
                paths = sorted(home.rglob("*"))
                result = self.run_install(home, copied)
                self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                self.assertIn(f"{local}: muse_effort must be minimal, low, medium, high, xhigh, max or null", result.stdout)
                self.assertNotIn("ACTION ", result.stdout)
                self.assertEqual(sorted(home.rglob("*")), paths)
                self.assertEqual({str(path.relative_to(home)): path.read_bytes() for path in home.rglob("*") if path.is_file()}, before)

    def test_muse_model_invalid_values_refused(self):
        copied = self.copy_repo_without_local_machine_files("muse-model-invalid-repo")
        for index, value in enumerate(("", " ", [], {}, 123, False, "muse&echo", "muse|echo", "-muse", "muse\n", "muse/model")):
            with self.subTest(value=value):
                home = self.new_home(f"muse-model-invalid-{index}-home")
                local = home / ".claude" / "local" / "machine.local.json"
                local.parent.mkdir(parents=True)
                local.write_text(json.dumps({"muse_model": value}), encoding="utf-8")
                before = {str(path.relative_to(home)): path.read_bytes() for path in home.rglob("*") if path.is_file()}
                paths = sorted(home.rglob("*"))
                result = self.run_install(home, copied)
                self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                self.assertIn(f"{local}: muse_model must match [A-Za-z0-9][A-Za-z0-9._-]* or be null", result.stdout)
                self.assertNotIn("ACTION ", result.stdout)
                self.assertEqual(sorted(home.rglob("*")), paths)
                self.assertEqual({str(path.relative_to(home)): path.read_bytes() for path in home.rglob("*") if path.is_file()}, before)

    def test_kimi_model_validation(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            source = home / ".claude" / "local" / "machine.local.json"
            for value in (None, "kimi-code/kimi-for-coding", "Model_1.0-test", "0"):
                with self.subTest(value=value):
                    module.validate_machine_efforts({"kimi_model": value}, lambda key: source)
            for value in ("", " ", [], {}, 123, False, "kimi&echo", "kimi|echo", "-kimi", "kimi\n", " kimi"):
                with self.subTest(value=value):
                    with self.assertRaises(ValueError) as caught:
                        module.validate_machine_efforts({"kimi_model": value}, lambda key: source)
                    self.assertEqual(str(caught.exception), f"{source}: kimi_model must match [A-Za-z0-9][A-Za-z0-9._/-]* or be null")

    def test_kimi_effort_validation(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            source = home / ".claude" / "local" / "machine.local.json"
            for value in (None, "low", "high", "max"):
                with self.subTest(value=value):
                    module.validate_machine_efforts({"kimi_effort": value}, lambda key: source)
            for value in ("", " ", "medium", "LOW", 1, [], {}):
                with self.subTest(value=value):
                    with self.assertRaises(ValueError) as caught:
                        module.validate_machine_efforts({"kimi_effort": value}, lambda key: source)
                    self.assertEqual(str(caught.exception), f"{source}: kimi_effort must be low, high, max or null")

    def test_effort_null_disables_changes(self):
        home = self.new_home("effort-null-home")
        copied = self.copy_codex_effort_repo("effort-null-repo")
        local = home / ".claude" / "local" / "machine.local.json"
        local.parent.mkdir(parents=True)
        local.write_text(json.dumps({"codex_effort": None, "claude_effort": None}), encoding="utf-8")
        models = {"claude-opus-5-5": {"effortLevel": "high", "keep": True}}
        settings_path = home / ".claude" / "settings.json"
        settings_path.write_text(json.dumps({"modelSettings": models}), encoding="utf-8")
        config = home / ".codex" / "config.toml"
        config.parent.mkdir()
        original = b'\xef\xbb\xbfmodel_reasoning_effort = "high"\r\n'
        config.write_bytes(original)
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(config.read_bytes(), original)
        self.assertNotIn(f"ACTION  {config} ", result.stdout)
        self.assertEqual(read_json_test(settings_path)["modelSettings"], models)

    def test_effort_dry_run_writes_nothing(self):
        home = self.new_home("effort-dry-home")
        copied = self.copy_codex_effort_repo("effort-dry-repo")
        config = home / ".codex" / "config.toml"
        config.parent.mkdir()
        original = b'model_reasoning_effort = "medium"\r\n'
        config.write_bytes(original)
        paths = sorted(home.rglob("*"))
        result = self.run_install(home, copied, ["--dry-run"])
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn(f"ACTION  {config}  (would write)", result.stdout)
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(sorted(home.rglob("*")), paths)

    def test_codex_effort_already_set_is_unchanged(self):
        home = self.new_home("effort-unchanged-home")
        copied = self.copy_codex_effort_repo("effort-unchanged-repo")
        config = home / ".codex" / "config.toml"
        config.parent.mkdir()
        original = b"\xef\xbb\xbfmodel_reasoning_effort  = 'high' # keep\r\n"
        config.write_bytes(original)
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(config.read_bytes(), original)
        self.assertIn(f"ACTION  {config}  (unchanged)", result.stdout)
        self.assertFalse(list((home / ".claude" / "local").glob("backup-*/.codex/config.toml")))

    def assert_codex_effort_skipped(self, name, original, reason):
        home = self.new_home(f"effort-skip-{name}-home")
        copied = self.copy_codex_effort_repo(f"effort-skip-{name}-repo")
        config = home / ".codex" / "config.toml"
        config.parent.mkdir()
        config.write_bytes(original)
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(config.read_bytes(), original)
        self.assertIn(f"ACTION  {config}  (skipped ({reason}))", result.stdout)
        self.assertFalse(list((home / ".claude" / "local").glob("backup-*/.codex/config.toml")))

    @unittest.skipUnless(sys.version_info >= (3, 11), "requires tomllib")
    def test_codex_effort_indented_key_is_skipped(self):
        self.assert_codex_effort_skipped("indented", b'  model_reasoning_effort = "high"\n',
                                       "model_reasoning_effort present in a form the installer does not rewrite")

    @unittest.skipUnless(sys.version_info >= (3, 11), "requires tomllib")
    def test_codex_effort_quoted_key_is_skipped(self):
        self.assert_codex_effort_skipped("quoted", b'"model_reasoning_effort" = "high"\n',
                                       "model_reasoning_effort present in a form the installer does not rewrite")

    @unittest.skipUnless(sys.version_info >= (3, 11), "requires tomllib")
    def test_codex_effort_after_multiline_string_is_skipped(self):
        self.assert_codex_effort_skipped("multiline", b'notes = """\n[Rules]\nkeep\n"""\nmodel_reasoning_effort = "high"\n',
                                       "model_reasoning_effort present in a form the installer does not rewrite")

    @unittest.skipUnless(sys.version_info >= (3, 11), "requires tomllib")
    def test_codex_effort_after_multiline_string_without_table_header_is_skipped(self):
        self.assert_codex_effort_skipped("multiline-no-header", b'notes = """\nkeep\n"""\nmodel_reasoning_effort = "high"\n',
                                       "model_reasoning_effort present in a form the installer does not rewrite")

    @unittest.skipUnless(sys.version_info >= (3, 11), "requires tomllib")
    def test_codex_effort_invalid_toml_is_skipped(self):
        for index, original in enumerate((
            b'model_reasoning_effort = "high"\n[broken',
            b'model_reasoning_effort = "high"\nmodel_reasoning_effort = "low"\n',
            b'model = "test"\rmodel_reasoning_effort = "high"\r[profile]\rkeep = true',
            b'model = "\xff"\n',
        )):
            with self.subTest(index=index):
                self.assert_codex_effort_skipped(f"invalid-{index}", original, "config.toml did not parse")

    def test_codex_effort_preserves_inline_comment(self):
        home = self.new_home("effort-comment-home")
        copied = self.copy_codex_effort_repo("effort-comment-repo")
        config = home / ".codex" / "config.toml"
        config.parent.mkdir()
        original = b'model_reasoning_effort = "medium" # bumped for refactors\r\n'
        config.write_bytes(original)
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(config.read_bytes(), b'model_reasoning_effort = "high" # bumped for refactors\r\n')
        self.assertIn(f"ACTION  {config}  (written)", result.stdout)

    def test_codex_effort_without_tomllib_skips_insertion(self):
        home = self.new_home("effort-no-tomllib-home")
        config = home / ".codex" / "config.toml"
        config.parent.mkdir()
        original = b'model = "test"\n# \xff\n'
        config.write_bytes(original)
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        installer = mock.Mock(home=home)
        with mock.patch.dict(sys.modules, {"tomllib": None}):
            module.install_codex_effort(installer, {"codex_effort": "medium"})
        installer.write_bytes.assert_not_called()
        installer.action.assert_called_once_with(config, "skipped (no tomllib to confirm the key is absent)")
        self.assertEqual(config.read_bytes(), original)

    def test_codex_effort_without_tomllib_skips_indented_key(self):
        home = self.new_home("effort-no-tomllib-indented-home")
        config = home / ".codex" / "config.toml"
        config.parent.mkdir()
        original = b'  model_reasoning_effort = "high"\r\n'
        config.write_bytes(original)
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        installer = module.Installer(home, REPO, False)
        with mock.patch.dict(sys.modules, {"tomllib": None}), contextlib.redirect_stdout(io.StringIO()) as output:
            module.install_codex_effort(installer, {"codex_effort": "medium"})
        self.assertIn(f"ACTION  {config}  (skipped (no tomllib to confirm the key is absent))", output.getvalue())
        self.assertEqual(config.read_bytes(), original)
        self.assertIsNone(installer.backup_root)

    def test_codex_effort_without_tomllib_replaces_recognised_key(self):
        home = self.new_home("effort-no-tomllib-replace-home")
        config = home / ".codex" / "config.toml"
        config.parent.mkdir()
        config.write_bytes(b'model_reasoning_effort = "high" # keep\r\n# \xff\r\n')
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        installer = module.Installer(home, REPO, False)
        with mock.patch.dict(sys.modules, {"tomllib": None}), contextlib.redirect_stdout(io.StringIO()) as output:
            module.install_codex_effort(installer, {"codex_effort": "medium"})
        self.assertEqual(config.read_bytes(), b'model_reasoning_effort = "medium" # keep\r\n# \xff\r\n')
        self.assertIn(f"ACTION  {config}  (written)", output.getvalue())

    def test_effort_helpers_apply_defaults_without_install(self):
        home = self.new_home("effort-direct-default-home")
        config = home / ".codex" / "config.toml"
        config.parent.mkdir()
        config.write_bytes(b'model_reasoning_effort = "medium"\n')
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        installer = module.Installer(home, REPO, False)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            module.install_codex_effort(installer, {})
        self.assertEqual(config.read_bytes(), b'model_reasoning_effort = "high"\n')
        self.assertIn(f"ACTION  {config}  (written)", output.getvalue())
        settings = module.merge_settings({}, {}, home)
        self.assertEqual(settings["modelSettings"], {
            "claude-fable-5-2": {"effortLevel": "medium"},
            "claude-fable-5-1": {"effortLevel": "medium"},
            "claude-opus-5-6": {"effortLevel": "high"},
            "claude-opus-5-5": {"effortLevel": "high"},
            "claude-sonnet-5-6": {"effortLevel": "medium"},
            "claude-sonnet-5-5": {"effortLevel": "medium"},
            "claude-haiku-5-5": {"effortLevel": "medium"},
        })

    def test_effort_extended_values_allow_claude_xhigh(self):
        copied = self.copy_codex_effort_repo("effort-extended-repo")
        for effort in ("minimal", "xhigh"):
            for key in ("codex_effort", "claude_effort"):
                with self.subTest(effort=effort, key=key):
                    home = self.new_home(f"effort-extended-{effort}-{key}-home")
                    local = home / ".claude" / "local" / "machine.local.json"
                    local.parent.mkdir(parents=True)
                    local.write_text(json.dumps({key: effort if key == "codex_effort" else {"model": effort}}), encoding="utf-8")
                    config = home / ".codex" / "config.toml"
                    config.parent.mkdir()
                    original = b'model_reasoning_effort = "medium"\n'
                    config.write_bytes(original)
                    result = self.run_install(home, copied)
                    if key == "codex_effort":
                        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                        self.assertEqual(config.read_bytes(), f'model_reasoning_effort = "{effort}"\n'.encode("ascii"))
                    elif effort == "xhigh":
                        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                        settings = read_json_test(home / ".claude" / "settings.json")
                        self.assertEqual(settings["modelSettings"]["model"]["effortLevel"], "xhigh")
                    else:
                        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                        self.assertIn("claude_effort must be a model map with values low, medium, high or xhigh, or null", result.stdout)
                        self.assertNotIn("ACTION ", result.stdout)
                        self.assertEqual(config.read_bytes(), original)

    def test_statusline_weather_writes_fresh_config(self):
        home = self.new_home("weather-fresh-home")
        copied = self.copy_repo_without_local_machine_files("weather-fresh-repo")
        path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(path)
        machine["statusline_weather"] = {"city": "Testville", "lat": 1.5, "lon": 2.5}
        path.write_text(json.dumps(machine), encoding="utf-8")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        config = home / ".claude" / "local" / "statusline.conf"
        self.assertEqual(config.read_bytes(), b"STATUSLINE_CITY=Testville\nSTATUSLINE_LAT=1.5\nSTATUSLINE_LON=2.5\n")
        self.assertIn(f"ACTION  {config}  (written)", result.stdout)

    def test_statusline_weather_preserves_existing_config(self):
        home = self.new_home("weather-existing-home")
        copied = self.copy_repo_without_local_machine_files("weather-existing-repo")
        path = copied / "machines" / f"{TEST_MACHINE}.local.json"
        path.write_text(json.dumps({"statusline_weather": {"city": "Testville", "lat": 1.5, "lon": 2.5}}), encoding="utf-8")
        config = home / ".claude" / "local" / "statusline.conf"
        config.parent.mkdir(parents=True)
        original = b"custom\r\n\xff"
        config.write_bytes(original)
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(config.read_bytes(), original)
        self.assertIn(f"ACTION  {config}  (unchanged)", result.stdout)
        self.assertFalse(list(config.parent.glob("backup-*/.claude/local/statusline.conf")))

    def test_statusline_weather_dry_run_and_home_override(self):
        home = self.new_home("weather-override-home")
        copied = self.copy_repo_without_local_machine_files("weather-override-repo")
        path = copied / "machines" / f"{TEST_MACHINE}.local.json"
        path.write_text(json.dumps({"statusline_weather": None}), encoding="utf-8")
        local = home / ".claude" / "local" / "machine.local.json"
        local.parent.mkdir(parents=True)
        local.write_text(json.dumps({"statusline_weather": {"city": "Testville", "lat": 1.5, "lon": 2.5}}), encoding="utf-8")
        config = local.parent / "statusline.conf"
        dry_run = self.run_install(home, copied, ["--dry-run"])
        self.assertEqual(dry_run.returncode, 0, dry_run.stderr or dry_run.stdout)
        self.assertIn(f"ACTION  {config}  (would write)", dry_run.stdout)
        self.assertFalse(config.exists())
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(config.read_bytes(), b"STATUSLINE_CITY=Testville\nSTATUSLINE_LAT=1.5\nSTATUSLINE_LON=2.5\n")

    def test_statusline_weather_inactive_is_silent(self):
        for index, values in enumerate(({}, {"statusline_weather": None}, {"statusline": False, "statusline_weather": {"city": "Testville", "lat": 1.5, "lon": 2.5}})):
            with self.subTest(values=values):
                home = self.new_home(f"weather-inactive-{index}-home")
                copied = self.copy_repo_without_local_machine_files(f"weather-inactive-{index}-repo")
                path = copied / "machines" / f"{TEST_MACHINE}.json"
                machine = read_json_test(path)
                machine.pop("statusline_weather", None)
                machine.update(values)
                path.write_text(json.dumps(machine), encoding="utf-8")
                result = self.run_install(home, copied)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                self.assertFalse((home / ".claude" / "local" / "statusline.conf").exists())
                self.assertNotIn("statusline.conf", result.stdout)

    def test_statusline_weather_home_object_replaces_tracked_object(self):
        home = self.new_home("weather-replace-home")
        copied = self.copy_repo_without_local_machine_files("weather-replace-repo")
        tracked = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(tracked)
        machine["statusline_weather"] = {"city": "Testville source", "lat": 1.5, "lon": 2.5}
        tracked.write_text(json.dumps(machine), encoding="utf-8")
        local = home / ".claude" / "local" / "machine.local.json"
        local.parent.mkdir(parents=True)
        weather = {"city": "Testville", "lat": 1.5, "lon": 2.5}
        local.write_text(json.dumps({"statusline_weather": weather}), encoding="utf-8")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(read_json_test(local.parent / "machine.json")["statusline_weather"], weather)

    def test_deep_merge_replace_policy_is_opt_in(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        weather = {"city": "Testville", "lat": 1.5, "lon": 2.5}
        base = {"section": {"left": 1}, "statusline_weather": weather}
        override = {"section": {"right": 2}, "statusline_weather": {"city": "Testville"}}
        self.assertEqual(installer.deep_merge(base, override), {"section": {"left": 1, "right": 2}, "statusline_weather": weather})
        self.assertEqual(installer.deep_merge(base, override, replace_whole=frozenset({"section"})), {"section": {"right": 2}, "statusline_weather": weather})

    def test_deep_merge_replace_policy_does_not_apply_to_nested_weather(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        weather = {"city": "Testville", "lat": 1.5, "lon": 2.5}
        base = {"statusline_weather": weather, "settings": {"statusline_weather": weather}}
        override = {"statusline_weather": {"city": "Testville"}, "settings": {"statusline_weather": {"lat": 2.5}}}
        result = installer.deep_merge(base, override, replace_whole=frozenset({"statusline_weather"}))
        self.assertEqual(result["statusline_weather"], {"city": "Testville"})
        self.assertEqual(result["settings"]["statusline_weather"], {"city": "Testville", "lat": 2.5, "lon": 2.5})

    def test_statusline_weather_invalid_refuses_install_before_writes(self):
        for present in (False, True):
            for location in ("tracked", "folder", "home"):
                for index, value in enumerate(({"city": "Testville"}, "Testville")):
                    with self.subTest(present=present, location=location, value=value):
                        home = self.new_home(f"weather-invalid-{present}-{location}-{index}-home")
                        copied = self.copy_repo_without_local_machine_files(f"weather-invalid-{present}-{location}-{index}-repo")
                        path = copied / "machines" / f"{TEST_MACHINE}.json"
                        machine = read_json_test(path)
                        machine.pop("statusline_weather", None)
                        if present:
                            machine["statusline_weather"] = {"city": "Testville", "lat": 1.5, "lon": 2.5}
                        path.write_text(json.dumps(machine), encoding="utf-8")
                        if location == "folder":
                            path = path.with_name(f"{TEST_MACHINE}.local.json")
                        elif location == "home":
                            path = home / ".claude" / "local" / "machine.local.json"
                        machine = read_json_test(path) if path.is_file() else {}
                        machine["statusline_weather"] = value
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(json.dumps(machine), encoding="utf-8")
                        before = {item.relative_to(home): item.read_bytes() for item in home.rglob("*") if item.is_file()}
                        result = self.run_install(home, copied)
                        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                        self.assertEqual(result.stdout, f"install refused: {path}: statusline_weather must be null or an object with city, lat and lon\n")
                        self.assertEqual({item.relative_to(home): item.read_bytes() for item in home.rglob("*") if item.is_file()}, before)
                        self.assertNotIn("ACTION ", result.stdout)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_statusline_weather_invalid_refuses_bundle(self):
        for location in ("tracked", "folder"):
            for index, value in enumerate(({"city": "Testville"}, "Testville")):
                with self.subTest(location=location, value=value):
                    copied = self.copy_repo_without_local_machine_files(f"weather-invalid-bundle-{location}-{index}-repo")
                    relative = f"machines/{TEST_MACHINE}{'.local' if location == 'folder' else ''}.json"
                    path = copied / relative
                    machine = read_json_test(path) if path.is_file() else {}
                    machine["statusline_weather"] = value
                    path.write_text(json.dumps(machine), encoding="utf-8")
                    bundle = self.base / f"weather-invalid-{location}-{index}.zip"
                    result = self.run_bundle(copied, bundle)
                    self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                    self.assertEqual(result.stdout.splitlines()[-1], f"bundle refused: {relative}: statusline_weather must be null or an object with city, lat and lon")
                    self.assertFalse(bundle.exists())

    def test_statusline_weather_schema_and_number_rendering(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        valid = {"city": "Testville", "lat": 1.5, "lon": 2.5}
        invalid = [False, [], {}, dict(valid, extra=True), dict(valid, city=""), dict(valid, city="  "), dict(valid, city=1.5), dict(valid, lat=True), dict(valid, lon=False), dict(valid, lat="1.5"), dict(valid, lon=None), dict(valid, lat=91), dict(valid, lat=-91), dict(valid, lon=181), dict(valid, lon=-181), dict(valid, lat=float("nan"))]
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "source.json: statusline_weather must be null or an object with city, lat and lon"):
                    installer.validate_statusline_weather({"statusline_weather": value}, lambda key: "source.json")
        for latitude, longitude in ((1.5, 2.5), (-90, -180), (90, 180)):
            with self.subTest(latitude=latitude, longitude=longitude):
                weather = dict(valid, lat=latitude, lon=longitude)
                installer.validate_statusline_weather({"statusline_weather": weather}, lambda key: "source.json")
                writer = mock.Mock()
                installer.install_statusline(writer, REPO, self.base, {"statusline_weather": weather})
                writer.write_bytes.assert_called_once_with(self.base / ".claude" / "local" / "statusline.conf", f"STATUSLINE_CITY=Testville\nSTATUSLINE_LAT={json.dumps(latitude)}\nSTATUSLINE_LON={json.dumps(longitude)}\n".encode("utf-8"))

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_statusline_invalid_flag_refuses_bundle(self):
        copied = self.copy_repo_without_local_machine_files("statusline-invalid-bundle-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["statusline"] = "yes"
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        bundle = self.base / "statusline-invalid-bundle.zip"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertEqual(result.stdout.splitlines()[-1], f"bundle refused: machines/{TEST_MACHINE}.json: statusline must be true or false")
        self.assertFalse(bundle.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_statusline_bundle_contains_script_even_when_disabled(self):
        copied = self.copy_repo_without_local_machine_files("statusline-bundle-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["statusline"] = False
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        bundle = self.base / "statusline-bundle.zip"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        with zipfile.ZipFile(bundle) as archive:
            self.assertEqual(archive.read("claude/statusline-command.sh"), (copied / "claude" / "statusline-command.sh").read_bytes())

    def test_statusline_missing_source_is_skipped(self):
        for present in (False, True):
            with self.subTest(present=present):
                home = self.new_home(f"statusline-missing-{present}-home")
                copied = self.copy_repo_without_local_machine_files(f"statusline-missing-{present}-repo")
                (copied / "claude" / "statusline-command.sh").unlink()
                settings_path = home / ".claude" / "settings.json"
                settings_path.parent.mkdir(parents=True)
                foreign = {"type": "command", "command": "custom-status"}
                settings_path.write_text(json.dumps({"statusLine": foreign} if present else {}), encoding="utf-8")
                result = self.run_install(home, copied)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                destination = home / ".claude" / "statusline-command.sh"
                self.assertIn(f"ACTION  {destination}  (skipped (no claude/statusline-command.sh in the install folder))", result.stdout)
                self.assertFalse(destination.exists())
                settings = read_json_test(settings_path)
                self.assertEqual("statusLine" in settings, present)
                if present:
                    self.assertEqual(settings["statusLine"], foreign)

    def test_statusline_home_override_preserves_local_config(self):
        home = self.new_home("statusline-home-override-home")
        copied = self.copy_repo_without_local_machine_files("statusline-home-override-repo")
        local_path = home / ".claude" / "local" / "machine.local.json"
        local_path.parent.mkdir(parents=True)
        local_path.write_text(json.dumps({"statusline": False}), encoding="utf-8")
        config = local_path.parent / "statusline.conf"
        content = b"STATUSLINE_CITY=Testville\nSTATUSLINE_LAT=1.5\nSTATUSLINE_LON=2.5\n"
        config.write_bytes(content)
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertFalse((home / ".claude" / "statusline-command.sh").exists())
        self.assertNotIn("statusLine", read_json_test(home / ".claude" / "settings.json"))
        self.assertEqual(config.read_bytes(), content)

    def test_statusline_replacement_keeps_script_backup(self):
        home = self.new_home("statusline-backup-home")
        copied = self.copy_repo_without_local_machine_files("statusline-backup-repo")
        destination = home / ".claude" / "statusline-command.sh"
        destination.parent.mkdir(parents=True)
        original = b"#!/usr/bin/env bash\nprintf custom\n"
        destination.write_bytes(original)
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(destination.read_bytes(), (copied / "claude" / "statusline-command.sh").read_bytes())
        backups = list((home / ".claude" / "local").glob("backup-*/.claude/statusline-command.sh"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original)

    def test_keybindings_merge_and_idempotence(self):
        home = self.new_home("keybindings-home")
        copied = self.copy_repo_without_local_machine_files("keybindings-repo")
        path = home / ".claude" / "keybindings.json"
        path.parent.mkdir(parents=True)
        original = {"bindings": [
            {"context": "Chat", "bindings": {"ctrl+e": "chat:externalEditor"}, "custom": True},
            {"context": "Other", "bindings": {"escape": None}},
        ], "custom": "preserved"}
        path.write_text(json.dumps(original), encoding="utf-8")
        first = self.run_install(home, copied)
        self.assertEqual(first.returncode, 0, first.stderr)
        merged = read_json_test(path)
        self.assertEqual(merged["bindings"][0]["bindings"], {
            "ctrl+e": "chat:externalEditor", "meta+v": "chat:imagePaste",
        })
        self.assertTrue(merged["bindings"][0]["custom"])
        self.assertEqual(merged["bindings"][1], original["bindings"][1])
        self.assertEqual(merged["custom"], "preserved")
        before = path.read_bytes()
        before_tree = sorted(item.relative_to(home).as_posix() for item in home.rglob("*"))
        second = self.run_install(home, copied)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(sorted(item.relative_to(home).as_posix() for item in home.rglob("*")), before_tree)
        self.assertIn(f"{path}  (unchanged)", second.stdout)

    def test_keybindings_null_is_preserved(self):
        home = self.new_home("keybindings-null-home")
        copied = self.copy_repo_without_local_machine_files("keybindings-null-repo")
        path = home / ".claude" / "keybindings.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"bindings": [
            {"context": "Chat", "bindings": {"meta+v": None}},
        ]}), encoding="utf-8")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(read_json_test(path)["bindings"][0]["bindings"]["meta+v"])

    def test_keybindings_invalid_json_uses_defaults(self):
        home = self.new_home("keybindings-invalid-home")
        copied = self.copy_repo_without_local_machine_files("keybindings-invalid-repo")
        path = home / ".claude" / "keybindings.json"
        path.parent.mkdir(parents=True)
        path.write_text("not json", encoding="utf-8")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(read_json_test(path), read_json_test(copied / "claude" / "keybindings.json"))
        self.assertIn("replaced (existing file was not valid JSON, backup kept)", result.stdout)
        backups = list((home / ".claude" / "local").rglob("keybindings.json"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), "not json")

    def test_bad_keybinding_defaults_are_skipped(self):
        for index, content in enumerate((b"not json", b"[]", b"null", b"\xff")):
            with self.subTest(content=content):
                home = self.new_home(f"bad-default-home-{index}")
                copied = self.copy_repo_without_local_machine_files(f"bad-default-repo-{index}")
                (copied / "claude" / "keybindings.json").write_bytes(content)
                result = self.run_install(home, copied)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("skipped (claude/keybindings.json in the install folder is not a JSON object)", result.stdout)
                self.assertFalse((home / ".claude" / "keybindings.json").exists())

    def test_keybindings_read_errors_are_handled(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        home = self.new_home("read-error-home")
        path = home / ".claude" / "keybindings.json"
        path.parent.mkdir(parents=True)
        path.write_text("not json", encoding="utf-8")
        installer = mock.Mock()
        defaults = read_json_test(REPO / "claude" / "keybindings.json")
        with mock.patch.object(module, "read_json", side_effect=OSError("unreadable defaults")):
            module.install_keybindings(installer, REPO, home)
        installer.write_bytes.assert_not_called()
        installer.action.assert_called_once_with(path, "skipped (claude/keybindings.json in the install folder is not a JSON object)")
        installer.reset_mock()
        with mock.patch.object(module, "read_json", side_effect=[defaults, OSError("unreadable existing")]):
            module.install_keybindings(installer, REPO, home)
        installer.action.assert_called_once_with(path, "replaced (existing file was not valid JSON, backup kept)")
        installer.write_bytes.assert_called_once_with(path, module.json_bytes(defaults))

    def test_non_object_keybinding_entries_are_preserved(self):
        home = self.new_home("non-object-binding-home")
        copied = self.copy_repo_without_local_machine_files("non-object-binding-repo")
        path = home / ".claude" / "keybindings.json"
        path.parent.mkdir(parents=True)
        original = b'{"bindings": [null, "custom"]}'
        path.write_bytes(original)
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(path.read_bytes(), original)
        self.assertIn("skipped (unexpected shape, left as is)", result.stdout)

    def test_duplicate_keybinding_contexts_are_preserved(self):
        home = self.new_home("duplicate-binding-home")
        copied = self.copy_repo_without_local_machine_files("duplicate-binding-repo")
        path = home / ".claude" / "keybindings.json"
        path.parent.mkdir(parents=True)
        original = b'{"bindings": [{"context": "Chat"}, {"context": "Chat"}]}'
        path.write_bytes(original)
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(path.read_bytes(), original)
        self.assertIn("skipped (unexpected shape, left as is)", result.stdout)

    def test_keybindings_missing_context_is_appended(self):
        home = self.new_home("keybindings-context-home")
        copied = self.copy_repo_without_local_machine_files("keybindings-context-repo")
        path = home / ".claude" / "keybindings.json"
        path.parent.mkdir(parents=True)
        block = {"context": "Other", "bindings": {"escape": None}}
        path.write_text(json.dumps({"bindings": [block]}), encoding="utf-8")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(read_json_test(path)["bindings"], [
            block, {"context": "Chat", "bindings": {"meta+v": "chat:imagePaste"}},
        ])

    def test_missing_keybindings_source_is_skipped(self):
        home = self.new_home("keybindings-missing-home")
        copied = self.copy_repo_without_local_machine_files("keybindings-missing-repo")
        (copied / "claude" / "keybindings.json").unlink()
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("skipped (no claude/keybindings.json in the install folder)", result.stdout)
        self.assertFalse((home / ".claude" / "keybindings.json").exists())
        self.assertTrue((home / ".claude" / "settings.json").is_file())

    def test_unexpected_keybindings_shapes_are_preserved(self):
        for index, document in enumerate((
            [], {"bindings": {}}, {"bindings": None},
            {"bindings": [{"context": "Chat", "bindings": []}]},
            {"bindings": [{"context": "Chat", "bindings": None}]},
        )):
            with self.subTest(document=document):
                home = self.new_home(f"keybindings-shape-home-{index}")
                copied = self.copy_repo_without_local_machine_files(f"keybindings-shape-repo-{index}")
                path = home / ".claude" / "keybindings.json"
                path.parent.mkdir(parents=True)
                original = json.dumps(document, indent=4).encode("utf-8")
                path.write_bytes(original)
                result = self.run_install(home, copied)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(path.read_bytes(), original)
                self.assertIn("skipped (unexpected shape, left as is)", result.stdout)

    def test_keybindings_merge_does_not_alias_defaults(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        defaults = read_json_test(REPO / "claude" / "keybindings.json")
        merged = installer.merge_keybindings({}, defaults)
        self.assertIsNot(merged["bindings"], defaults["bindings"])
        merged["bindings"][0]["bindings"]["meta+v"] = None
        self.assertEqual(defaults["bindings"][0]["bindings"]["meta+v"], "chat:imagePaste")

    def test_draft_wrap_hook_is_installed_once(self):
        home = self.new_home("draft-wrap-home")
        copied = self.copy_repo_without_local_machine_files("draft-wrap-repo")
        settings_path = home / ".claude" / "settings.json"
        settings_path.parent.mkdir()
        settings_path.write_text(json.dumps({"hooks": {"PreToolUse": [{
            "matcher": "Bash|PowerShell", "hooks": [{"type": "command", "command": "python gh_account_guard.py"}],
        }]}}), encoding="utf-8")
        for attempt in range(2):
            result = self.run_install(home, copied)
            self.assertEqual(result.returncode, 0, result.stderr)
        settings = read_json_test(home / ".claude" / "settings.json")
        entries = [
            entry for entry in settings["hooks"]["PreToolUse"]
            if entry.get("matcher") == "Edit|MultiEdit|Write|NotebookEdit"
        ]
        self.assertEqual(len(entries), 1)
        commands = [hook["command"] for hook in entries[0]["hooks"]]
        self.assertEqual(sum("draft_wrap_guard.py" in command for command in commands), 1)
        self.assertIn("secret_guard.py", commands[-2])
        self.assertIn("draft_wrap_guard.py", commands[-1])
        machine = read_json_test(copied / "machines" / f"{TEST_MACHINE}.json")
        self.assertEqual(len(commands), 3 if machine.get("codex_first", True) else 2)
        shell_entries = [entry for entry in settings["hooks"]["PreToolUse"] if entry.get("matcher") == "Bash|PowerShell"]
        self.assertEqual(len(shell_entries), 1)
        commands = [hook["command"] for hook in shell_entries[0]["hooks"]]
        self.assertEqual(len(commands), 3)
        self.assertEqual(sum("command_guard.py" in command for command in commands), 1)
        self.assertNotIn("gh_account_guard.py", json.dumps(settings["hooks"]["PreToolUse"]))
        self.assertIn("secret_guard.py", commands[0])
        self.assertIn("destructive_guard.py", commands[1])
        self.assertIn("command_guard.py", commands[2])
        self.assertTrue((home / ".claude" / "hooks" / "command_guard.py").is_file())

    def test_temp_sweep_hook_install_replaces_stale_entries(self):
        home = self.new_home("temp sweep home")
        copied = self.copy_repo_without_local_machine_files("temp-sweep-repo")
        settings_path = home / ".claude" / "settings.json"
        settings_path.parent.mkdir()
        unrelated = {"matcher": "startup", "hooks": [{"type": "command", "command": "custom-start"}]}
        stale = {"matcher": "resume", "hooks": [{"type": "command", "command": "python old/temp_sweep.py"}]}
        settings_path.write_text(json.dumps({"hooks": {"SessionStart": [unrelated, stale, stale]}}), encoding="utf-8")
        destination = home / ".claude" / "hooks" / "temp_sweep.py"
        with mock.patch.dict(os.environ, {key: str(home) for key in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME")}):
            for _ in range(2):
                result = self.run_install(home, copied)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                entries = read_json_test(settings_path)["hooks"]["SessionStart"]
                self.assertIn(unrelated, entries)
                self.assertTrue(destination.is_file())
                matches = [entry for entry in entries if "temp_sweep" in json.dumps(entry)]
                if sys.platform == "win32":
                    self.assertEqual(len(matches), 1)
                    self.assertEqual(matches[0]["matcher"], "startup")
                    hook, = matches[0]["hooks"]
                    self.assertEqual(hook["type"], "command")
                    self.assertTrue(hook["command"].endswith(f' "{destination.as_posix()}" --hook'), hook)
                else:
                    self.assertEqual(matches, [])

    def test_codex_first_hook_merge_respects_flag_and_removes_old_entries(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        home = self.new_home("codex-first-merge-home")
        for machine in ({}, {"codex_first": True}, {"codex_first": False}):
            with self.subTest(machine=machine):
                stale = [{"hooks": [{"command": name}]} for name in (
                    "codex-first-guard.ps1", "codex_first_guard.py", "secret-guard.ps1",
                    "secret_guard.py", "draft_wrap_guard.py", "destructive_guard.py",
                    "gh_account_guard.py", "command_guard.py",
                )]
                unrelated = {"matcher": "Read", "hooks": [{"command": "custom-pre"}]}
                settings = {"hooks": {"PreToolUse": stale + [unrelated]}}
                filenames = ["secret_guard.py", "draft_wrap_guard.py"]
                if machine.get("codex_first", True):
                    filenames.insert(0, "codex_first_guard.py")
                expected = [installer.command_hook(Path(sys.executable), home / ".claude" / "hooks" / name) for name in filenames]
                for attempt in range(2):
                    settings = installer.merge_settings(settings, machine, home)
                    entries = settings["hooks"]["PreToolUse"]
                    self.assertEqual(len(entries), 3)
                    self.assertEqual(entries[0], unrelated)
                    self.assertEqual(entries[1], {"matcher": "Edit|MultiEdit|Write|NotebookEdit", "hooks": expected})
                    self.assertEqual(entries[2], {"matcher": "Bash|PowerShell", "hooks": [
                        installer.command_hook(Path(sys.executable), home / ".claude" / "hooks" / name)
                        for name in ("secret_guard.py", "destructive_guard.py", "command_guard.py")
                    ]})
                    if machine.get("codex_first") is False:
                        self.assertNotIn("codex_first_guard", json.dumps(settings))

    def test_install_home_local_codex_first_overrides_folder_and_keeps_hook_file(self):
        home = self.new_home("codex-first-home")
        copied = self.copy_repo_without_local_machine_files("codex-first-repo")
        (copied / "machines" / f"{TEST_MACHINE}.local.json").write_text(json.dumps({"codex_first": True}), encoding="utf-8")
        local_path = home / ".claude" / "local" / "machine.local.json"
        local_path.parent.mkdir(parents=True)
        local_path.write_text(json.dumps({"codex_first": False}), encoding="utf-8")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertNotIn("codex_first_guard", (home / ".claude" / "settings.json").read_text(encoding="utf-8"))
        self.assertTrue((home / ".claude" / "hooks" / "codex_first_guard.py").is_file())

    def test_install_home_publish_controls_clone_markers(self):
        for tracked in (None, False, True):
            for publish in (True, False):
                with self.subTest(tracked=tracked, publish=publish):
                    label = f"home-publish-{tracked}-{publish}"
                    home = self.new_home(label + "-home")
                    copied = self.copy_repo_without_local_machine_files(label + "-repo")
                    machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
                    machine = read_json_test(machine_path)
                    machine.pop("publish", None)
                    if tracked is not None:
                        machine["publish"] = tracked
                    machine_path.write_text(json.dumps(machine), encoding="utf-8")
                    (copied / "INSTALL.md").write_text("bundle fixture\n", encoding="utf-8")
                    (copied / ".git").mkdir()
                    (copied / "machines" / f"{TEST_MACHINE}.local.json").write_text(json.dumps({"publish": not publish}), encoding="utf-8")
                    local_path = home / ".claude" / "local" / "machine.local.json"
                    local_path.parent.mkdir(parents=True)
                    local_path.write_text(json.dumps({"publish": publish}), encoding="utf-8")
                    before = sorted(home.rglob("*"))
                    result = self.run_install(home, copied)
                    if tracked:
                        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                        self.assertEqual((local_path.parent / "harness-mode").read_text(encoding="utf-8"), "bundle\n")
                    else:
                        self.assertEqual(result.returncode, 1, result.stderr or result.stdout)
                        self.assertIn("this install folder holds both INSTALL.md and .git:", result.stderr)
                        self.assertEqual(sorted(home.rglob("*")), before)

    def test_install_rejects_invalid_tracked_publish_despite_local_override(self):
        home = self.new_home("tracked-publish-invalid-home")
        copied = self.copy_repo_without_local_machine_files("tracked-publish-invalid-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["publish"] = "true"
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        local_path = home / ".claude" / "local" / "machine.local.json"
        local_path.parent.mkdir(parents=True)
        local_path.write_text(json.dumps({"publish": True}), encoding="utf-8")
        before = sorted(home.rglob("*"))
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertEqual(result.stdout, f"install refused: {machine_path}: publish must be true or false\n")
        self.assertNotIn("usage:", result.stderr)
        self.assertEqual(sorted(home.rglob("*")), before)

    def test_install_non_boolean_flags_refuse_before_writes_with_source(self):
        for key in ("codex_first", "publish", "progress_line"):
            for location in ("tracked", "folder", "home"):
                for index, value in enumerate(("false", 0, None)):
                    with self.subTest(key=key, location=location, value=value):
                        label = f"invalid-{key}-{location}-{index}"
                        home = self.new_home(label + "-home")
                        copied = self.copy_repo_without_local_machine_files(label + "-repo")
                        path = copied / "machines" / f"{TEST_MACHINE}.json"
                        if location == "folder":
                            path = path.with_name(f"{TEST_MACHINE}.local.json")
                        elif location == "home":
                            path = home / ".claude" / "local" / "machine.local.json"
                        machine = read_json_test(path) if path.is_file() else {}
                        machine[key] = value
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(json.dumps(machine), encoding="utf-8")
                        before = sorted(home.rglob("*"))
                        result = self.run_install(home, copied)
                        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                        self.assertIn(f"install refused: {path}: {key} must be true or false\n", result.stdout)
                        self.assertNotIn("usage:", result.stdout + result.stderr)
                        self.assertFalse((home / ".claude" / "local" / "machine-name").exists())
                        self.assertEqual(sorted(home.rglob("*")), before)

    def test_context_save_hook_merge_preserves_entries_and_is_idempotent(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        home = self.new_home("context-save-merge-home")
        unrelated = {"matcher": "Read", "hooks": [{"type": "command", "command": "custom-post"}]}
        stale = {"matcher": "Write", "hooks": [{"type": "command", "command": "python old/context_save_nudge.py"}]}
        stale_brief = {"matcher": "Write", "hooks": [{"type": "command", "command": "python old/pr_brief_nudge.py"}]}
        existing = {"hooks": {"PostToolUse": [unrelated, stale, stale_brief, stale, stale_brief]}}
        expected = {"matcher": "Bash|PowerShell|Edit|MultiEdit|Write|Agent", "hooks": [installer.command_hook(
            Path(sys.executable), home / ".claude" / "hooks" / "context_save_nudge.py",
        )]}
        brief = {"matcher": "Bash|PowerShell", "hooks": [installer.command_hook(
            Path(sys.executable), home / ".claude" / "hooks" / "pr_brief_nudge.py",
        )]}
        title = {"matcher": "Bash|PowerShell", "hooks": [installer.command_hook(
            Path(sys.executable), home / ".claude" / "hooks" / "turn_progress.py",
        )]}
        for attempt in range(2):
            existing = installer.merge_settings(existing, {}, home)
            self.assertEqual(existing["hooks"]["PostToolUse"], [unrelated, expected, brief, title])
        fresh = installer.merge_settings({}, {}, home)
        self.assertEqual(fresh["hooks"]["PostToolUse"], [expected, brief, title])

    def test_disabled_context_save_hook_removes_stale_entries(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        home = self.new_home("disabled-context-save-home")
        machine = {"name": TEST_MACHINE, "client": False, "os": "linux", "context_save_at": 0, "settings": {}}
        unrelated = {"hooks": [{"type": "command", "command": "custom-post"}]}
        stale = {"hooks": [{"type": "command", "command": "python context_save_nudge.py"}]}
        existing = {"hooks": {"PostToolUse": [stale, unrelated, stale]}}
        brief = {"matcher": "Bash|PowerShell", "hooks": [installer.command_hook(
            Path(sys.executable), home / ".claude" / "hooks" / "pr_brief_nudge.py",
        )]}
        title = {"matcher": "Bash|PowerShell", "hooks": [installer.command_hook(
            Path(sys.executable), home / ".claude" / "hooks" / "turn_progress.py",
        )]}
        for attempt in range(2):
            existing = installer.merge_settings(existing, machine, home)
            self.assertEqual(existing["hooks"]["PostToolUse"], [unrelated, brief, title])
        self.assertEqual(installer.merge_settings({}, machine, home)["hooks"]["PostToolUse"], [brief, title])


    def test_terminal_title_merge_respects_statusline_and_machine_environment(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        home = self.new_home("terminal-title-merge-home")
        env_key = "CLAUDE_CODE_DISABLE_TERMINAL_TITLE"
        for machine, available in (
            ({"terminal_title": False}, True), ({"progress_line": False}, True),
            ({"statusline": False}, True), ({}, False),
        ):
            with self.subTest(machine=machine, available=available):
                settings = installer.merge_settings({}, machine, home, statusline_available=available)
                self.assertNotIn("turn_progress.py", json.dumps(settings["hooks"]["PostToolUse"]))
                self.assertNotIn(env_key, settings["env"])

        for enabled, value in ((True, "0"), (False, "1")):
            with self.subTest(enabled=enabled):
                machine = {"terminal_title": enabled, "settings": {"env": {env_key: value}}}
                settings = installer.merge_settings({}, machine, home)
                self.assertEqual(settings["env"][env_key], value)
                self.assertEqual("turn_progress.py" in json.dumps(settings["hooks"]["PostToolUse"]), enabled)
        settings = installer.merge_settings({"env": {env_key: "0"}}, {"terminal_title": False}, home)
        self.assertEqual(settings["env"][env_key], "0")

    def test_unexpected_post_tool_use_shape_is_replaced(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        home = self.new_home("post-tool-use-shape-home")
        for value in (None, "custom-post", {"hooks": []}, 5):
            for machine in ({}, {"context_save_at": 0}, {"context_save_at": False}):
                with self.subTest(value=value, machine=machine):
                    existing = {"hooks": {"PostToolUse": value}}
                    merged = installer.merge_settings(existing, machine, home)
                    expected = installer.merge_settings({}, machine, home)
                    self.assertEqual(merged["hooks"]["PostToolUse"], expected["hooks"]["PostToolUse"])

    def test_dry_run_writes_nothing(self):
        home = self.new_home("dry-home")
        copied = self.copy_repo_without_local_machine_files("dry-repo")
        result = self.run_install(home, copied, extra=["--dry-run"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(home.iterdir()), [])
        self.assertIn("(would write)", result.stdout)
        self.assertIs(read_json_test(copied / "machines" / f"{TEST_MACHINE}.json")["design"], False)
        self.assertFalse(any(line.startswith("design:") for line in result.stdout.splitlines()))

    def test_design_defaults_true_without_probe(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            with mock.patch.object(module.subprocess, "run") as run:
                self.assertIs(module.validate_machine_flags({}, {"design": True}, lambda key: "source.json")["design"], True)
                self.assertTrue(module.conditional_markdown_condition("design", {}, REPO))
            run.assert_not_called()

    def test_design_default_reports_once_after_actions(self):
        copied = self.copy_repo_without_local_machine_files("design-default-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine.pop("design", None)
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        home = self.new_home("design-default-home")
        result = self.run_install(home, copied, ["--dry-run"])
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        lines = result.stdout.splitlines()
        reports = [line for line in lines if line.startswith("design:")]
        self.assertEqual(len(reports), 1, result.stdout)
        self.assertTrue(reports[0].startswith("design: Playwright "), reports[0])
        self.assertEqual(lines[-2:], [reports[0], "install complete"])
        self.assertEqual(list(home.iterdir()), [])

    def test_design_local_false_suppresses_report(self):
        copied = self.copy_repo_without_local_machine_files("design-disabled-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["design"] = True
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        (copied / "machines" / f"{TEST_MACHINE}.local.json").write_text(json.dumps({"design": False}), encoding="utf-8")
        home = self.new_home("design-disabled-home")
        result = self.run_install(home, copied, ["--dry-run"])
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertFalse(any(line.startswith("design:") for line in result.stdout.splitlines()))
        self.assertEqual(list(home.iterdir()), [])

    def test_design_invalid_flag_names_merged_source(self):
        for location in ("tracked", "local", "home"):
            with self.subTest(location=location):
                copied = self.copy_repo_without_local_machine_files(f"design-invalid-{location}-repo")
                home = self.new_home(f"design-invalid-{location}-home")
                path = (home / ".claude" / "local" / "machine.local.json" if location == "home" else
                        copied / "machines" / f"{TEST_MACHINE}{'.local' if location == 'local' else ''}.json")
                path.parent.mkdir(parents=True, exist_ok=True)
                machine = read_json_test(path) if path.is_file() else {}
                machine["design"] = "yes"
                path.write_text(json.dumps(machine), encoding="utf-8")
                result = self.run_install(home, copied, ["--dry-run"])
                self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                self.assertIn(f"install refused: {path}: design must be true or false", result.stdout)
                self.assertNotIn("ACTION  ", result.stdout)

    def test_design_python_invalid_names_merged_source(self):
        for location, value in (("tracked", None), ("local", ""), ("home", "  ")):
            with self.subTest(location=location, value=value):
                copied = self.copy_repo_without_local_machine_files(f"design-python-{location}-repo")
                home = self.new_home(f"design-python-{location}-home")
                path = (home / ".claude" / "local" / "machine.local.json" if location == "home" else
                        copied / "machines" / f"{TEST_MACHINE}{'.local' if location == 'local' else ''}.json")
                path.parent.mkdir(parents=True, exist_ok=True)
                machine = read_json_test(path) if path.is_file() else {}
                machine["python"] = value
                path.write_text(json.dumps(machine), encoding="utf-8")
                result = self.run_install(home, copied, ["--dry-run"])
                self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                self.assertIn(f"install refused: {path}: python must be a path string", result.stdout)
                self.assertNotIn("ACTION  ", result.stdout)
        with self.gh_credentials_fixture() as (module, installer, home):
            for value in (False, 1, [], {}):
                with self.subTest(value=value):
                    with self.assertRaisesRegex(ValueError, "source.json: python must be a path string"):
                        module.validate_machine_python({"python": value}, lambda key: "source.json")

    def test_design_report_ready_uses_interpreter_home_and_timeout(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            for machine in ({}, {"python": "python3"}):
                with self.subTest(machine=machine):
                    with mock.patch.object(module.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "1.57.0\n", "")) as run:
                        self.assertEqual(module.design_report_line(machine, REPO), "design: Playwright 1.57.0 with Chromium ready")
                    arguments, keywords = run.call_args
                    self.assertEqual(arguments[0], [machine.get("python", sys.executable), "-c", mock.ANY])
                    self.assertIn("chromium.launch(headless=True)", arguments[0][2])
                    self.assertIn("browser.close()", arguments[0][2])
                    self.assertIn("manager.stop()", arguments[0][2])
                    self.assertIn("EXTERNALLY-MANAGED", arguments[0][2])
                    self.assertIn("base_prefix", arguments[0][2])
                    self.assertIn("sysconfig", arguments[0][2])
                    self.assertEqual(keywords["cwd"], str(Path.home()))
                    self.assertEqual(keywords["timeout"], 60)
                    self.assertTrue(keywords["capture_output"])
                    self.assertFalse(keywords["check"])

    def test_design_report_failures_return_install_command(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            interpreter = "python3"
            expected = f"design: Playwright missing; run: {interpreter} -m pip install playwright, then {interpreter} -m playwright install chromium"
            for failure in (
                subprocess.CompletedProcess([], 1, "", "failure"),
                subprocess.CompletedProcess([], 1, "externally-managed\nextra", ""),
                subprocess.CompletedProcess([], 1, "something else", ""),
                subprocess.TimeoutExpired([], 60),
                OSError("unavailable"),
            ):
                with self.subTest(failure=failure):
                    with mock.patch.object(module.subprocess, "run") as run:
                        if isinstance(failure, Exception):
                            run.side_effect = failure
                        else:
                            run.return_value = failure
                        self.assertEqual(module.design_report_line({"python": interpreter}, REPO), expected)
                        self.assertEqual(run.call_args.args[0], [interpreter, "-c", mock.ANY])
                        self.assertEqual(run.call_args.kwargs["cwd"], str(Path.home()))

    def test_design_report_probe_failure_checks_current_interpreter(self):
        import sysconfig

        with self.gh_credentials_fixture() as (module, installer, home):
            with mock.patch.object(module.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "")) as run:
                module.design_report_line({}, REPO)
            script = "import sys\nsys.modules['playwright'] = None\n" + run.call_args.args[0][2]
            result = subprocess.run([sys.executable, "-I", "-c", script], capture_output=True, text=True, timeout=scaled(60))
            try:
                managed = sys.prefix == sys.base_prefix and (Path(sysconfig.get_path("stdlib")) / "EXTERNALLY-MANAGED").is_file()
            except Exception:
                managed = False
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(result.stdout, "externally-managed\n" if managed else "")

    def test_design_interpreter_commands_quote_whitespace(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            for interpreter, command in (
                ("C:/Program Files/py/python.exe", '"C:/Program Files/py/python.exe"'),
                ("C:/py/python.exe", "C:/py/python.exe"),
                ("python3", "python3"),
                ("fixture\tpython", '"fixture\tpython"'),
            ):
                with self.subTest(interpreter=interpreter):
                    machine = {"python": interpreter}
                    with mock.patch.object(module.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "")) as run:
                        report = module.design_report_line(machine, REPO)
                    self.assertEqual(run.call_args.args[0], [interpreter, "-c", mock.ANY])
                    self.assertEqual(report, f"design: Playwright missing; run: {command} -m pip install playwright, then {command} -m playwright install chromium")
                    with mock.patch.object(module.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "externally-managed\n", "")):
                        report = module.design_report_line(machine, REPO)
                    self.assertEqual(report, f"design: Playwright missing; run: {command} -m pip install --break-system-packages playwright, then {command} -m playwright install chromium")
                    text = module.bundle_install_text(TEST_MACHINE, "date", "commit", "gate", machine=machine)
                    self.assertIn(f"4. Design renders need Playwright: run {command} -m pip install playwright, then {command} -m playwright install chromium, with the interpreter the machine file names; install.py prints design: Playwright ... ready once it is, and where pip refuses the first command because the interpreter is externally managed, the design line install.py prints carries the flag to add.\n", text)

    def test_design_report_resolves_relative_interpreter_against_repo(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            repo = Path("/r")
            for interpreter, expected in (("venv/bin/python", str((repo / "venv/bin/python").resolve())), ("python3", "python3")):
                with self.subTest(interpreter=interpreter):
                    with mock.patch.object(module.Path, "home", return_value=home), mock.patch.object(module.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "")) as run:
                        report = module.design_report_line({"python": interpreter}, repo)
                    self.assertEqual(run.call_args.args[0], [expected, "-c", mock.ANY])
                    self.assertEqual(run.call_args.kwargs["cwd"], str(home))
                    self.assertEqual(report, f"design: Playwright missing; run: {expected} -m pip install playwright, then {expected} -m playwright install chromium")

    def test_bundle_design_step_numbering_and_opt_out(self):
        with self.gh_credentials_fixture() as (module, installer, home):
            for publish in (True, False):
                for proxy in (True, False):
                    for design in (True, False):
                        with self.subTest(publish=publish, proxy=proxy, design=design):
                            machine = {"python": "fixture/python.exe"}
                            if proxy:
                                machine["proxy"] = {"key_file": "~/client.key"}
                            text = module.bundle_install_text(TEST_MACHINE, "date", "commit", "gate", design=design, publish=publish, machine=machine)
                            steps = re.findall(r"^(\d+)\. (.*)$", text, re.MULTILINE)
                            self.assertEqual([int(number) for number, _ in steps], list(range(1, 5 + int(proxy) + int(design))))
                            self.assertTrue(steps[-1][1].startswith("Restart"))
                            if design:
                                self.assertTrue(steps[-3][1].startswith("Real run:"))
                                self.assertEqual(steps[-2][1], "Design renders need Playwright: run fixture/python.exe -m pip install playwright, then fixture/python.exe -m playwright install chromium, with the interpreter the machine file names; install.py prints design: Playwright ... ready once it is, and where pip refuses the first command because the interpreter is externally managed, the design line install.py prints carries the flag to add.")
                            else:
                                self.assertNotIn("Playwright", text)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_design_local_flag_and_interpreter(self):
        copied = self.copy_repo_without_local_machine_files("design-bundle-repo")
        local = copied / "machines" / f"{TEST_MACHINE}.local.json"
        for design in (True, False, "yes"):
            with self.subTest(design=design):
                local.write_text(json.dumps({"design": design, "python": "fixture/python.exe"}), encoding="utf-8")
                output = self.base / f"design-bundle-{design}.zip"
                result = self.run_bundle(copied, output)
                if design == "yes":
                    self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                    self.assertIn(f"machines/{TEST_MACHINE}.local.json: design must be true or false", result.stdout)
                    self.assertFalse(output.exists())
                else:
                    self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                    with zipfile.ZipFile(output) as archive:
                        text = archive.read("INSTALL.md").decode("utf-8")
                    if design:
                        self.assertIn("fixture/python.exe -m pip install playwright, then fixture/python.exe -m playwright install chromium", text)
                    else:
                        self.assertNotIn("Playwright", text)
        local.write_text(json.dumps({"python": False}), encoding="utf-8")
        output = self.base / "design-bundle-invalid-python.zip"
        result = self.run_bundle(copied, output)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn(f"machines/{TEST_MACHINE}.local.json: python must be a path string", result.stdout)
        self.assertFalse(output.exists())

    def test_local_machine_override(self):
        home = self.new_home("override-home")
        copied = self.copy_repo_without_local_machine_files("override-repo")
        override = {
            "settings": {"autoMode_environment": ["local override"]}
        }
        (copied / "machines" / f"{TEST_MACHINE}.local.json").write_text(
            json.dumps(override), encoding="utf-8"
        )
        local_facts = "# Local machine facts\n\nLocal test content.\n"
        (copied / "machines" / f"{TEST_MACHINE}.local.md").write_text(
            local_facts, encoding="utf-8"
        )
        result = self.run_install(home, repo=copied)
        self.assertEqual(result.returncode, 0, result.stderr)
        settings = read_json_test(home / ".claude" / "settings.json")
        self.assertEqual(settings["autoMode"]["environment"], ["local override"])
        self.assertEqual(
            (home / ".claude" / "local" / "machine.local.md").read_text(
                encoding="utf-8"
            ),
            local_facts,
        )

    def test_bundle_excludes_nested_shared_markdown(self):
        settings = (REPO / ".claude" / "settings.json").read_bytes()
        self.assertIn("**/claude/CLAUDE.md", json.loads(settings)["claudeMdExcludes"])
        module, copied, home, machine, folder = self.pack_fixture("fixturetool")
        entries = dict(self.pack_bundle_entries(module, copied, machine))
        self.assertEqual(entries[".claude/settings.json"], settings)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_directory(self):
        copied = self.copy_repo_without_local_machine_files("bundle-directory-repo")
        bundle = self.base / "bundle-directory"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        for relative in (
            "install.py",
            "install-manifest.json",
            ".claude/settings.json",
            "INSTALL.md",
            "claude/CLAUDE.md",
            "claude/keybindings.json",
            "claude/hooks/draft_wrap_guard.py",
            "claude/hooks/hooks_test.py",
            f"machines/{TEST_MACHINE}.md",
            f"machines/{TEST_MACHINE}.json",
            "codex/AGENTS.md",
            "tools/check_writing.py",
            "tools/pr_review_runner.py",
            "tools/pr_review_prompts/review.txt",
        ):
            self.assertTrue((bundle / Path(relative)).is_file(), relative)
        for relative in (
            "bundle-terms.txt",
            "templates/humanizer-install.md",
            "portable-memory",
        ):
            self.assertFalse((bundle / Path(relative)).exists(), relative)
        machine = read_json_test(copied / "machines" / f"{TEST_MACHINE}.json")
        self.assertEqual((bundle / "tools" / "harvest.py").is_file(), machine.get("harvest", True))
        self.assertEqual((bundle / "README.md").is_file(), machine.get("publish", False))
        other_machines = sorted(
            path.stem for path in (copied / "machines").glob("*.json")
            if not path.name.endswith(".local.json") and path.stem != TEST_MACHINE
        )
        for name in other_machines:
            self.assertFalse((bundle / "machines" / f"{name}.json").exists(), name)

        home = self.new_home("bundle-install-home")
        installed = subprocess.run(
            [
                sys.executable,
                str(bundle / "install.py"),
                "--machine",
                TEST_MACHINE,
                "--home",
                str(home),
                "--no-tests",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertTrue((home / ".claude" / "CLAUDE.md").is_file())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_hook_tests_pass(self):
        if os.environ.get("HARNESS_BUNDLE_TEST_CHILD"):
            return
        copied = self.copy_repo_without_local_machine_files("bundle-hook-tests-repo")
        bundle = self.base / "bundle-hook-tests"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        home = self.new_home("bundle-hook-tests-home")
        child_scale = bundle_child_time_scale()
        environment = os.environ.copy()
        environment["HARNESS_REPO"] = str(bundle)
        environment["HARNESS_BUNDLE_TEST_CHILD"] = "1"
        environment["HARNESS_TEST_TIME_SCALE"] = str(child_scale)
        environment["HOME"] = str(home)
        completed = subprocess.run(
            [sys.executable, str(bundle / "claude" / "hooks" / "hooks_test.py")],
            cwd=bundle,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600 * child_scale,
            check=False,
        )
        output = completed.stdout + completed.stderr
        self.assertEqual(completed.returncode, 0, output)
        test_count = unittest.TestLoader().loadTestsFromModule(
            sys.modules[__name__]
        ).countTestCases()
        self.assertIn(f"Ran {test_count} tests", output)
        self.assertIn("OK", output)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_and_git_markers_are_refused(self):
        copied = self.copy_repo_without_local_machine_files("marker-conflict-repo")
        bundle = self.base / "marker-conflict-bundle"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        (bundle / ".git").mkdir()
        home = self.new_home("marker-conflict-home")
        installed = subprocess.run(
            [
                sys.executable,
                str(bundle / "install.py"),
                "--machine",
                TEST_MACHINE,
                "--home",
                str(home),
                "--no-tests",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(installed.returncode, 1)
        self.assertIn(
            "this install folder holds both INSTALL.md and .git: a bundle was "
            "unpacked over a clone. Delete the folder and unpack the bundle again.",
            installed.stderr,
        )
        self.assertEqual(list(home.iterdir()), [])

    def test_repository_mode(self):
        home = self.new_home("repository-mode-home")
        copied = self.copy_repo_without_local_machine_files("repository-mode-repo")
        (copied / ".git").mkdir()
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (home / ".claude" / "local" / "harness-mode").read_text(
                encoding="utf-8"
            ),
            "repository\n",
        )

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_zip(self):
        copied = self.copy_repo_without_local_machine_files("bundle-zip-repo")
        bundle = self.base / "bundle.zip"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertTrue(bundle.is_file())
        with zipfile.ZipFile(bundle) as archive:
            names = archive.namelist()
        self.assertIn("INSTALL.md", names)
        self.assertIn("install.py", names)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_harvest_flag_false_omits_export_tooling(self):
        copied = self.copy_repo_without_local_machine_files("bundle-harvest-false-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["harvest"] = False
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        bundle = self.base / "bundle-harvest-false.zip"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        with zipfile.ZipFile(bundle) as archive:
            names = archive.namelist()
            instructions = archive.read("INSTALL.md").decode("utf-8")
        self.assertNotIn("tools/harvest.py", names)
        self.assertFalse(any(name.startswith("claude/skills/harvest/") for name in names))
        self.assertIn("4. Restart Claude Code and run /setup; it asks for what this machine still needs (who you are, git identities, gh account, Codex model, engagement rules) and writes the local files.\n", instructions)
        self.assertNotIn("harvest", instructions)
        for relative in ("install.py", "claude/CLAUDE.md", "claude/hooks/hooks_test.py"):
            self.assertIn(relative, names)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_harvest_default_keeps_export_tooling(self):
        if not (REPO / "tools" / "harvest.py").is_file():
            self.skipTest("harvest tooling is absent from this bundle")
        copied = self.copy_repo_without_local_machine_files("bundle-harvest-default-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine.pop("harvest", None)
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        bundle = self.base / "bundle-harvest-default.zip"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        with zipfile.ZipFile(bundle) as archive:
            names = archive.namelist()
            instructions = archive.read("INSTALL.md").decode("utf-8")
        self.assertIn("tools/harvest.py", names)
        self.assertIn("claude/skills/harvest/SKILL.md", names)
        self.assertIn("4. Restart Claude Code and run /setup; it asks for what this machine still needs (who you are, git identities, gh account, Codex model, engagement rules) and writes the local files. Memories travel back with `python tools/harvest.py --export <folder>`.\n", instructions)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_harvest_non_boolean_is_refused(self):
        for index, (value, location) in enumerate((("no", "tracked"), (0, "tracked"), ("no", "local"), ("no", "both"))):
            with self.subTest(value=value, location=location):
                copied = self.copy_repo_without_local_machine_files(f"bundle-harvest-invalid-{index}-repo")
                machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
                machine = read_json_test(machine_path)
                if location != "local":
                    machine["harvest"] = value
                machine_path.write_text(json.dumps(machine), encoding="utf-8")
                source = f"machines/{TEST_MACHINE}.json"
                if location != "tracked":
                    source = f"machines/{TEST_MACHINE}.local.json"
                    (copied / source).write_text(json.dumps({"harvest": value}), encoding="utf-8")
                bundle = self.base / f"bundle-harvest-invalid-{index}.zip"
                result = self.run_bundle(copied, bundle)
                self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                self.assertEqual(result.stdout.splitlines()[-1], f"bundle refused: {source}: harvest must be true or false")
                self.assertFalse(bundle.exists())

    @unittest.skipUnless((REPO / "tools" / "outside_review.py").is_file(), "plan tooling is absent from this bundle")
    def test_install_refuses_invalid_outside_review(self):
        copied = self.copy_repo_without_local_machine_files("outside-review-repo")
        home = self.base / "outside-review-home"
        home.mkdir()
        local = copied / "machines" / f"{TEST_MACHINE}.local.json"
        local.write_text(json.dumps({"outside_review": {"reviewer": {"ssh": ""}}}), encoding="utf-8")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn(f"{local.name}: outside_review.reviewer.ssh", result.stdout)
        self.assertEqual(list(home.iterdir()), [])

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_install_refuses_outside_review_without_plan_tools(self):
        copied = self.copy_repo_without_local_machine_files("outside-review-no-tool-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["plan_tools"] = False
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        folder = self.base / "outside-review-no-tool"
        result = self.run_bundle(copied, folder)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertFalse((folder / "tools/outside_review.py").exists())
        local = folder / "machines" / f"{TEST_MACHINE}.local.json"
        local.write_text(json.dumps({"outside_review": {}}), encoding="utf-8")
        home = self.new_home("outside-review-no-tool-home")
        result = subprocess.run(
            [sys.executable, str(folder / "install.py"), "--machine", TEST_MACHINE, "--home", str(home), "--no-tests"],
            cwd=folder, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertEqual(result.stdout, f"install refused: {local}: outside_review needs tools/outside_review.py, which this install does not carry\n")
        self.assertEqual(result.stderr, "")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_outside_review_follows_plan_tools(self):
        copied = self.copy_repo_without_local_machine_files("bundle-outside-review-repo")
        local = copied / "machines" / f"{TEST_MACHINE}.local.json"
        for enabled in (False, True):
            with self.subTest(plan_tools=enabled):
                local.write_text(json.dumps({"plan_tools": enabled}), encoding="utf-8")
                bundle = self.base / f"bundle-outside-review-{enabled}.zip"
                result = self.run_bundle(copied, bundle)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                with zipfile.ZipFile(bundle) as archive:
                    names = archive.namelist()
                for name in ("tools/outside_review.py", "tools/outside_review_test.py"):
                    self.assertEqual(name in names, enabled, name)
                self.assertEqual(any(name.startswith("claude/skills/outside-review/") for name in names), enabled)
                self.assertEqual("claude/skills/sky/SKILL.md" in names, enabled)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_plan_tools_false_omits_only_plan_tooling(self):
        omitted_files = (
            "tools/masterplan.py", "tools/masterplan_registry.py", "tools/masterplan_test.py",
            "tools/daily_collect.py", "tools/daily_collect_test.py", "tools/project_init.py",
            "tools/project_init_test.py", "tools/transcripts.py", "tools/transcripts_test.py",
            "templates/project-masterplan.json", "templates/project-plan.md", "templates/project-structure.md",
        )
        omitted_folders = (
            "claude/skills/masterplan/", "claude/skills/progress/", "claude/skills/daily/",
            "claude/skills/project-init/", "claude/skills/harness-audit/", "claude/skills/relay-prompt/",
            "claude/skills/t3-insights/", "tools/audit/",
        )
        for location in ("tracked", "local"):
            with self.subTest(location=location):
                copied = self.copy_repo_without_local_machine_files(f"bundle-plan-false-{location}-repo")
                machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
                if location == "local":
                    machine_path = machine_path.with_name(f"{TEST_MACHINE}.local.json")
                machine = read_json_test(machine_path) if machine_path.is_file() else {}
                machine["plan_tools"] = False
                machine_path.write_text(json.dumps(machine), encoding="utf-8")
                bundle = self.base / f"bundle-plan-false-{location}.zip"
                result = self.run_bundle(copied, bundle)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                with zipfile.ZipFile(bundle) as archive:
                    names = archive.namelist()
                for name in omitted_files:
                    self.assertNotIn(name, names)
                self.assertFalse(any(name.startswith(omitted_folders) for name in names))
                for name in (
                    "tools/agy_llm.py", "tools/pr_review_runner.py", "tools/pr_review_score.py",
                    "tools/pr_review_test.py", "tools/clip_image.ps1", "tools/pr_review_prompts/review.txt",
                    "tools/codex_sandbox_acl.ps1",
                    "tools/check_writing.py", "claude/skills/humanizer/SKILL.md",
                ):
                    self.assertIn(name, names)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_plan_tools_exclusion_ignores_case_at_every_add_site(self):
        copied = self.copy_repo_without_local_machine_files("bundle-plan-case-repo")
        source = copied / "tools" / "masterplan.py"
        variant = copied / "tools" / "MASTERPLAN.py"
        if source.exists():
            source.rename(variant)
        variant.write_text("# Fixture\n", encoding="utf-8")
        audit = copied / "tools" / "audit" / "fixture.py"
        audit.parent.mkdir(exist_ok=True)
        audit.write_text("# Fixture\n", encoding="utf-8")
        (copied / "machines" / f"{TEST_MACHINE}.local.json").write_text(json.dumps({"plan_tools": False}), encoding="utf-8")
        bundle = self.base / "bundle-plan-case.zip"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        with zipfile.ZipFile(bundle) as archive:
            names = [name.casefold() for name in archive.namelist()]
        self.assertNotIn("tools/masterplan.py", names)
        self.assertFalse(any(name.startswith("tools/audit/") for name in names))

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_owner_only_exclusion_at_every_add_site(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        watchdog_files = (
            "windows/SNIPPINGTOOL_WATCHDOG.ps1", "windows/Register_SnippingTool_Watchdog.ps1",
            "SNIPPINGTOOL_WATCHDOG_TEST.PY",
        )
        for index, (plan_tools, publish) in enumerate(((True, True), (True, False), (False, True), (False, False))):
            with self.subTest(plan_tools=plan_tools, publish=publish):
                copied = self.copy_repo_without_local_machine_files(f"bundle-owner-only-{index}-repo")
                for filename in ("release.py", "release_test.py", "RELEASE.py", "RELEASE_TEST.py", "harvest_test.py", "run_harvest.py", "install_scheduler.py", "HARVEST_TEST.py", "RUN_HARVEST.py", "INSTALL_SCHEDULER.py"):
                    (copied / "tools" / filename).write_text("# Synthetic owner fixture\n", encoding="utf-8")
                for filename in watchdog_files:
                    path = copied / "tools" / filename
                    path.parent.mkdir(exist_ok=True)
                    path.write_text("# Synthetic owner fixture\n", encoding="utf-8")
                (copied / "machines" / f"{TEST_MACHINE}.local.json").write_text(json.dumps({"plan_tools": plan_tools, "publish": publish}), encoding="utf-8")
                bundle = self.base / f"bundle-owner-only-{index}.zip"
                result = self.run_bundle(copied, bundle)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                with zipfile.ZipFile(bundle) as archive:
                    names = [name.casefold() for name in archive.namelist()]
                self.assertNotIn("tools/release.py", names)
                self.assertNotIn("tools/release_test.py", names)
                self.assertNotIn("tools/harvest_test.py", names)
                self.assertNotIn("tools/run_harvest.py", names)
                self.assertNotIn("tools/install_scheduler.py", names)
                entries = {}
                add, add_tree = installer.bundle_entry_adders(entries, plan_tools=plan_tools)
                source = copied / "tools" / "release.py"
                for relative in ("tools/release.py", "TOOLS/RELEASE.PY", "Tools/Release_Test.Py", "TOOLS/HARVEST_TEST.PY", "Tools/Run_Harvest.Py", "tools/install_scheduler.py"):
                    add(source, relative)
                for filename in watchdog_files:
                    add(source, f"Tools/{filename}")
                add_tree(copied / "tools", "TOOLS")
                self.assertFalse(any(name.casefold() in installer.OWNER_ONLY_EXCLUDED for name in entries))
                added_names = {name.casefold() for name in entries}
                for filename in watchdog_files:
                    relative = f"tools/{filename.casefold()}"
                    self.assertNotIn(relative, names)
                    self.assertNotIn(relative, added_names)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_publish_machine_overlay(self):
        copied = self.copy_repo_without_local_machine_files("bundle-overlay-repo")
        overlay = copied / "publish" / TEST_MACHINE
        overlay.mkdir(exist_ok=True)
        (overlay / "README.md").write_text("Synthetic overlay README\n", encoding="utf-8")
        for name in (TEST_MACHINE, "synthetic-overlay-other"):
            if name != TEST_MACHINE:
                for suffix in (".json", ".md"):
                    shutil.copyfile(copied / "machines" / f"{TEST_MACHINE}{suffix}", copied / "machines" / f"{name}{suffix}")
            machine_path = copied / "machines" / f"{name}.json"
            machine = read_json_test(machine_path)
            machine["publish"] = True
            machine_path.write_text(json.dumps(machine), encoding="utf-8")
            bundle = self.base / f"bundle-overlay-{name}.zip"
            result = subprocess.run([sys.executable, str(REPO / "install.py"), "--bundle", name, "--out", str(bundle), "--repo", str(copied), "--home", str(self.bundle_home(copied))], capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            with zipfile.ZipFile(bundle) as archive:
                source = overlay / "README.md" if name == TEST_MACHINE else copied / "publish" / "README.md"
                self.assertEqual(archive.read("README.md"), source.read_bytes())
                self.assertEqual(archive.read("LICENSE"), (copied / "publish" / "LICENSE").read_bytes())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_publish_overlay_refuses_stray_entries(self):
        for index, directory in enumerate((False, True)):
            with self.subTest(directory=directory):
                copied = self.copy_repo_without_local_machine_files(f"bundle-overlay-stray-{index}-repo")
                overlay = copied / "publish" / TEST_MACHINE
                overlay.mkdir(exist_ok=True)
                stray = overlay / ("README.md" if directory else "stray.txt")
                if directory:
                    stray.mkdir()
                else:
                    stray.write_text("Synthetic stray\n", encoding="utf-8")
                (copied / "machines" / f"{TEST_MACHINE}.local.json").write_text('{"publish": true}', encoding="utf-8")
                bundle = self.base / f"bundle-overlay-stray-{index}.zip"
                result = self.run_bundle(copied, bundle)
                self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                self.assertIn(stray.relative_to(copied).as_posix(), result.stdout)
                self.assertFalse(bundle.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_publish_overlay_passes_through_gate(self):
        copied = self.copy_repo_without_local_machine_files("bundle-overlay-gate-repo")
        overlay = copied / "publish" / TEST_MACHINE
        overlay.mkdir(exist_ok=True)
        (overlay / "README.md").write_text("bundleprobe" + " exclusion\n", encoding="utf-8")
        (copied / "machines" / f"{TEST_MACHINE}.local.json").write_text('{"publish": true}', encoding="utf-8")
        bundle = self.base / "bundle-overlay-gate.zip"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn("GATE README.md:1:", result.stdout)
        self.assertFalse(bundle.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_publish_overlay_keeps_root_files_required(self):
        copied = self.copy_repo_without_local_machine_files("bundle-overlay-required-repo")
        overlay = copied / "publish" / TEST_MACHINE
        overlay.mkdir(exist_ok=True)
        shutil.copyfile(copied / "publish" / "README.md", overlay / "README.md")
        (copied / "publish" / "README.md").unlink()
        (copied / "machines" / f"{TEST_MACHINE}.local.json").write_text('{"publish": true}', encoding="utf-8")
        result = self.run_bundle(copied, self.base / "bundle-overlay-required.zip")
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn("publish/README.md is missing", result.stdout)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_publish_overlay_preserves_root_notices(self):
        for index, preserve in enumerate((False, True)):
            with self.subTest(preserve=preserve):
                copied = self.copy_repo_without_local_machine_files(f"bundle-overlay-notices-{index}-repo")
                overlay = copied / "publish" / TEST_MACHINE
                overlay.mkdir(exist_ok=True)
                root = (copied / "publish" / "THIRD-PARTY-NOTICES.md").read_text(encoding="utf-8")
                path = overlay / "THIRD-PARTY-NOTICES.md"
                text = (root if preserve else "") + "\nSynthetic additional notice.\n"
                path.write_text(text, encoding="utf-8")
                (copied / "machines" / f"{TEST_MACHINE}.local.json").write_text('{"publish": true}', encoding="utf-8")
                bundle = self.base / f"bundle-overlay-notices-{index}.zip"
                result = self.run_bundle(copied, bundle)
                if preserve:
                    self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                    with zipfile.ZipFile(bundle) as archive:
                        self.assertEqual(archive.read("THIRD-PARTY-NOTICES.md"), path.read_bytes())
                else:
                    self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                    self.assertIn(path.relative_to(copied).as_posix(), result.stdout)
                    self.assertIn("must contain the full root", result.stdout)
                    self.assertFalse(bundle.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_publish_overlay_cannot_override_license(self):
        copied = self.copy_repo_without_local_machine_files("bundle-overlay-license-repo")
        overlay = copied / "publish" / TEST_MACHINE
        overlay.mkdir(exist_ok=True)
        path = overlay / "LICENSE"
        shutil.copyfile(copied / "publish" / "LICENSE", path)
        (copied / "machines" / f"{TEST_MACHINE}.local.json").write_text('{"publish": true}', encoding="utf-8")
        bundle = self.base / "bundle-overlay-license.zip"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn(path.relative_to(copied).as_posix(), result.stdout)
        self.assertIn("LICENSE cannot be overridden", result.stdout)
        self.assertFalse(bundle.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_plan_tools_default_keeps_plan_tooling(self):
        if not (REPO / "tools" / "masterplan.py").is_file():
            self.skipTest("plan tooling is absent from this bundle")
        copied = self.copy_repo_without_local_machine_files("bundle-plan-default-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine.pop("plan_tools", None)
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        bundle = self.base / "bundle-plan-default.zip"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        with zipfile.ZipFile(bundle) as archive:
            for name in ("tools/masterplan.py", "claude/skills/masterplan/SKILL.md", "tools/audit/hist.py", "templates/project-structure.md"):
                self.assertIn(name, archive.namelist())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_plan_tools_and_publish_non_boolean_are_refused(self):
        for key in ("plan_tools", "publish"):
            for index, (value, location) in enumerate((("no", "tracked"), (0, "tracked"), ("no", "local"), ("no", "both"))):
                with self.subTest(key=key, value=value, location=location):
                    copied = self.copy_repo_without_local_machine_files(f"bundle-{key}-invalid-{index}-repo")
                    machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
                    machine = read_json_test(machine_path)
                    if location != "local":
                        machine[key] = value
                    machine_path.write_text(json.dumps(machine), encoding="utf-8")
                    source = f"machines/{TEST_MACHINE}.json"
                    if location != "tracked":
                        source = f"machines/{TEST_MACHINE}.local.json"
                        (copied / source).write_text(json.dumps({key: value}), encoding="utf-8")
                    bundle = self.base / f"bundle-{key}-invalid-{index}.zip"
                    result = self.run_bundle(copied, bundle)
                    self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                    self.assertEqual(result.stdout.splitlines()[-1], f"bundle refused: {source}: {key} must be true or false")
                    self.assertFalse(bundle.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_publish_entries_and_instructions(self):
        for index, value in enumerate((True, False, None)):
            with self.subTest(publish=value):
                copied = self.copy_repo_without_local_machine_files(f"bundle-publish-{index}-repo")
                machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
                machine = read_json_test(machine_path)
                machine["design"] = True
                machine.pop("publish", None)
                if value is not None:
                    machine["publish"] = value
                machine_path.write_text(json.dumps(machine), encoding="utf-8")
                bundle = self.base / f"bundle-publish-{index}.zip"
                result = self.run_bundle(copied, bundle)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                with zipfile.ZipFile(bundle) as archive:
                    for name in ("README.md", "LICENSE", "THIRD-PARTY-NOTICES.md", ".gitignore", ".gitattributes"):
                        if value:
                            self.assertEqual(archive.read(name), (copied / "publish" / name).read_bytes())
                        else:
                            self.assertNotIn(name, archive.namelist())
                    instructions = archive.read("INSTALL.md").decode("utf-8")
                first = (f"1. Clone the repository as the harness install folder named in machines/{TEST_MACHINE}.md, or unpack this folder there. Update it later with git pull; a release replaces the shared files and never touches your local files."
                         if value else f"1. On a first install, unpack the zip as the harness install folder named in machines/{TEST_MACHINE}.md. On every later update, run `python install.py --unpack <zip>` inside the existing install folder (use the interpreter the machine file names), which writes the shipped files, removes files the previous release shipped and this one does not, and keeps everything else (handoffs, `.scratch/`, `bundles/`, `inbox/`, your local machine files, which it backs up under `.scratch/` before replacing). If the install folder's install.py does not know `--unpack` yet, extract install.py from the zip first (`unzip -o <zip> install.py` or Expand-Archive for that one file) and run that one.")
                steps = [line for line in instructions.splitlines() if re.match(r"\d+\. ", line)]
                self.assertEqual(steps[0], first)
                self.assertIn("Bundle gate applied:", result.stdout)
                self.assertIn("fingerprints", result.stdout)
                if value:
                    self.assertNotIn("Bundle gate applied", instructions)
                    self.assertNotIn(" from ", instructions.splitlines()[0])
                    self.assertNotIn("fingerprints", instructions)
                    self.assertEqual(steps[4], "5. Restart Claude Code and run /setup; it asks who you are, your git identities and gh account, and whether you use Codex CLI, and writes the local files.")
                    self.assertIn("4. Design renders need Playwright:", steps[3])
                else:
                    self.assertIn("Bundle gate applied:", instructions)
                    self.assertIn(" from ", instructions.splitlines()[0])
                    self.assertIn("fingerprints", instructions)
                if index == 0:
                    shared_steps = steps[1:3]
                else:
                    self.assertEqual(steps[1:3], shared_steps)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_public_excludes_usage_skill_but_addon_includes_it(self):
        copied = self.copy_repo_without_local_machine_files("bundle-public-usage-repo")
        bundle = self.base / "bundle-public-usage.zip"
        result = subprocess.run(
            [sys.executable, str(REPO / "install.py"), "--bundle", "public",
             "--out", str(bundle), "--repo", str(copied), "--home", str(self.bundle_home(copied))],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        with zipfile.ZipFile(bundle) as archive:
            self.assertFalse(any(name.startswith("claude/skills/usage/") for name in archive.namelist()))
        addon = self.base / "bundle-public-usage-addon.zip"
        result = self.run_addon(copied, addon, name="usage")
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        with zipfile.ZipFile(addon) as archive:
            self.assertIn("claude/skills/usage/SKILL.md", archive.namelist())

    def test_bundle_install_text_keeps_audit_details_only_when_not_published(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        date = "2026-09-16"
        commit = "fixture-commit"
        record = "Bundle gate applied: 1 global terms, 1 domain lists with 1 terms, fingerprints 1234abcd (owned: none)"
        for publish in (True, False):
            for harvest in (True, False):
                with self.subTest(publish=publish, harvest=harvest):
                    text = installer.bundle_install_text(TEST_MACHINE, date, commit, record, harvest=harvest, design=False, publish=publish)
                    header = f"# Harness bundle for {TEST_MACHINE}, built {date}"
                    if publish:
                        self.assertEqual(text.splitlines()[0], header)
                        for fragment in (commit, record, "Bundle gate applied", "fingerprints", "1234abcd"):
                            self.assertNotIn(fragment, text)
                        self.assertEqual(text.splitlines()[-1], "4. Restart Claude Code and run /setup; it asks who you are, your git identities and gh account, and whether you use Codex CLI, and writes the local files.")
                    else:
                        restart = "4. Restart Claude Code and run /setup; it asks for what this machine still needs (who you are, git identities, gh account, Codex model, engagement rules) and writes the local files."
                        if harvest:
                            restart += " Memories travel back with `python tools/harvest.py --export <folder>`."
                        self.assertEqual(text, (
                            f"{header} from {commit}\n\n{record}\n\n"
                            f"1. On a first install, unpack the zip as the harness install folder named in machines/{TEST_MACHINE}.md. On every later update, run `python install.py --unpack <zip>` inside the existing install folder (use the interpreter the machine file names), which writes the shipped files, removes files the previous release shipped and this one does not, and keeps everything else (handoffs, `.scratch/`, `bundles/`, `inbox/`, your local machine files, which it backs up under `.scratch/` before replacing). If the install folder's install.py does not know `--unpack` yet, extract install.py from the zip first (`unzip -o <zip> install.py` or Expand-Archive for that one file) and run that one.\n"
                            f"2. Dry run and read every line: `python install.py --machine {TEST_MACHINE} --dry-run` (use the interpreter the machine file names; where the permission classifier blocks config edits, run the real install with the ! prefix).\n"
                            f"3. Real run: `python install.py --machine {TEST_MACHINE}`. The hook tests run last and all must pass.\n"
                            f"{restart}\n"
                        ))

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_publish_missing_file_is_refused(self):
        for index, name in enumerate(("LICENSE", ".gitattributes")):
            with self.subTest(name=name):
                copied = self.copy_repo_without_local_machine_files(f"bundle-publish-missing-{index}-repo")
                (copied / "machines" / f"{TEST_MACHINE}.local.json").write_text(json.dumps({"publish": True}), encoding="utf-8")
                (copied / "publish" / name).unlink()
                bundle = self.base / f"bundle-publish-missing-{index}.zip"
                result = self.run_bundle(copied, bundle)
                self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                self.assertEqual(result.stdout.splitlines()[-1], f"bundle refused: publish/{name} is missing")
                self.assertFalse(bundle.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_publish_local_override_entries_pass_through_gate(self):
        copied = self.copy_repo_without_local_machine_files("bundle-publish-gate-repo")
        (copied / "machines" / f"{TEST_MACHINE}.local.json").write_text(json.dumps({"publish": True}), encoding="utf-8")
        for name in ("README.md", "LICENSE", "THIRD-PARTY-NOTICES.md", ".gitignore", ".gitattributes"):
            with (copied / "publish" / name).open("a", encoding="utf-8") as handle:
                handle.write("\nbundleprobe" + " exclusion\n")
        bundle = self.base / "bundle-publish-gate.zip"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        for name in ("README.md", "LICENSE", "THIRD-PARTY-NOTICES.md", ".gitignore", ".gitattributes"):
            self.assertIn(f"GATE {name}:", result.stdout)
        self.assertFalse(bundle.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_codex_first_non_boolean_is_refused(self):
        for index, (value, location) in enumerate((("no", "tracked"), (0, "tracked"), (None, "local"), ("no", "both"))):
            with self.subTest(value=value, location=location):
                copied = self.copy_repo_without_local_machine_files(f"bundle-codex-first-invalid-{index}-repo")
                machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
                machine = read_json_test(machine_path)
                if location != "local":
                    machine["codex_first"] = value
                machine_path.write_text(json.dumps(machine), encoding="utf-8")
                source = f"machines/{TEST_MACHINE}.json"
                if location != "tracked":
                    source = f"machines/{TEST_MACHINE}.local.json"
                    (copied / source).write_text(json.dumps({"codex_first": value}), encoding="utf-8")
                bundle = self.base / f"bundle-codex-first-invalid-{index}.zip"
                result = self.run_bundle(copied, bundle)
                self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                self.assertEqual(result.stdout.splitlines()[-1], f"bundle refused: {source}: codex_first must be true or false")
                self.assertFalse(bundle.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_published_bundle_installs_from_clone_and_hook_tests_pass(self):
        if os.environ.get("HARNESS_BUNDLE_TEST_CHILD"):
            self.skipTest("nested bundle test run")
        copied = self.copy_repo_without_local_machine_files("published-clone-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine.update({"harvest": False, "plan_tools": False, "codex_first": False, "publish": True, "delete": []})
        machine.pop("codex_model", None)
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        bundle = self.base / "published-clone.zip"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        unpacked = self.base / "published-clone"
        with zipfile.ZipFile(bundle) as archive:
            archive.extractall(unpacked)
        self.assertTrue((unpacked / ".gitattributes").is_file())
        (unpacked / ".git").mkdir()
        home = self.new_home("published-clone-home")
        installed = subprocess.run(
            [sys.executable, str(unpacked / "install.py"), "--machine", TEST_MACHINE, "--home", str(home), "--no-tests"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(installed.returncode, 0, installed.stderr or installed.stdout)
        self.assertNotIn("codex_model", read_json_test(home / ".claude" / "local" / "machine.json"))
        self.assertEqual((home / ".claude" / "local" / "harness-mode").read_text(encoding="utf-8"), "bundle\n")
        self.assertNotIn("codex_first_guard", (home / ".claude" / "settings.json").read_text(encoding="utf-8"))
        for relative in ("tools/masterplan.py", "tools/audit", "tools/harvest.py", "claude/skills/harvest"):
            self.assertFalse((unpacked / relative).exists(), relative)
        self.assertEqual(list((unpacked / "machines").glob("*.json")), [unpacked / "machines" / f"{TEST_MACHINE}.json"])
        child_scale = bundle_child_time_scale()
        environment = os.environ.copy()
        environment.pop("HARNESS_TEST_MACHINE", None)
        environment["HARNESS_REPO"] = str(unpacked)
        environment["HARNESS_BUNDLE_TEST_CHILD"] = "1"
        environment["HARNESS_TEST_TIME_SCALE"] = str(child_scale)
        environment["HOME"] = str(home)
        completed = subprocess.run(
            [sys.executable, str(unpacked / "claude" / "hooks" / "hooks_test.py")],
            cwd=unpacked, env=environment, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=600 * child_scale, check=False,
        )
        output = completed.stdout + completed.stderr
        self.assertEqual(completed.returncode, 0, output)
        test_count = unittest.TestLoader().loadTestsFromModule(sys.modules[__name__]).countTestCases()
        self.assertIn(f"Ran {test_count} tests", output)
        self.assertIn("OK", output)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_directory_exclusion_ignores_case_and_trailing_slash(self):
        if not (REPO / "claude" / "skills" / "harvest").is_dir():
            self.skipTest("harvest skill is absent from this bundle")
        copied = self.copy_repo_without_local_machine_files("bundle-exclusion-case-repo")
        skill = copied / "claude" / "skills" / "harvest"
        skill.rename(skill.with_name("HaRvEsT"))
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["harvest"] = False
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        bundle = self.base / "bundle-exclusion-case.zip"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        with zipfile.ZipFile(bundle) as archive:
            names = archive.namelist()
        self.assertFalse(any(name.casefold().startswith("claude/skills/harvest/") for name in names))
        self.assertNotIn("templates/humanizer-install.md", names)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_machine_terms_refuse(self):
        copied = self.copy_repo_without_local_machine_files("bundle-machine-gate-repo")
        whole_term = "bundleprobe" + " word"
        substring_term = "bundleprobe" + "fragment"
        terms_path = self.bundle_terms_file(copied)
        terms_path.write_text(
            f"# Machine exclusions\n\n{whole_term}\nsubstr:{substring_term}\n",
            encoding="utf-8",
        )
        skill = copied / "claude" / "skills" / "save" / "SKILL.md"
        original = skill.read_text(encoding="utf-8")
        line_number = len((original + "\n").splitlines()) + 1
        for term, content in (
            (whole_term, whole_term.upper().replace(" ", "\t")),
            (substring_term, "prefix" + substring_term.upper() + "suffix"),
        ):
            with self.subTest(term=term):
                skill.write_text(original + "\n" + content + "\n", encoding="utf-8")
                bundle = self.base / "bundle-machine-refused"
                result = self.run_bundle(copied, bundle)
                self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                self.assertIn(
                    f"GATE claude/skills/save/SKILL.md:{line_number}: {term}", result.stdout
                )
                self.assertIn("bundle refused: 1 hits", result.stdout)
                self.assertRegex(result.stdout, r"bundle gate: [1-9]\d* global terms, 2 terms from 1 domain lists, owned: none")
                self.assertFalse(bundle.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_machine_terms_stay_out(self):
        copied = self.copy_repo_without_local_machine_files("bundle-machine-clean-repo")
        whole_term = "bundleprobe" + " word"
        substring_term = "bundleprobe" + "fragment"
        terms_path = self.bundle_terms_file(copied)
        terms_path.write_text(
            f"# Machine exclusions\n\n{whole_term}\nsubstr:{substring_term}\n",
            encoding="utf-8",
        )
        skill = copied / "claude" / "skills" / "save" / "SKILL.md"
        with skill.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write("\nprefix" + whole_term + "suffix\n")
        bundle = self.base / "bundle-machine-clean.zip"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn("bundle written", result.stdout)
        self.assertRegex(result.stdout, r"bundle gate: [1-9]\d* global terms, 2 terms from 1 domain lists, owned: none")
        with zipfile.ZipFile(bundle) as archive:
            names = archive.namelist()
        self.assertFalse(any(Path(name).name == terms_path.name for name in names))
        self.assertFalse(any("bundle-terms" in Path(name).parts for name in names))
        self.assertFalse(any(name.endswith(".bundle-terms.txt") for name in names))

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_requires_domain_lists(self):
        for client in (True, False):
            with self.subTest(client=client):
                copied = self.copy_repo_without_local_machine_files(f"bundle-no-domains-{client}-repo", client=client, terms=False)
                bundle = self.base / f"bundle-no-domains-{client}"
                result = self.run_bundle(copied, bundle)
                folder = self.bundle_terms_file(copied).parent
                self.assert_bundle_refused(
                    result, bundle,
                    f"bundle refused: no domain lists under {folder} (one file per engagement or product family, see README)",
                )

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_refuses_missing_owned_domain(self):
        copied = self.copy_repo_without_local_machine_files("bundle-missing-owned-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["owns"] = ["missing"]
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        bundle = self.base / "bundle-missing-owned"
        result = self.run_bundle(copied, bundle)
        missing = self.bundle_terms_file(copied).with_name("missing.txt")
        self.assert_bundle_refused(result, bundle, f"bundle refused: machines/{TEST_MACHINE}.json owns missing but {missing} does not exist")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_rejects_terms_file_entry(self):
        copied = self.copy_repo_without_local_machine_files("bundle-terms-entry-repo")
        relative = "claude/skills/save/probe.bundle-terms.txt"
        (copied / relative).write_text("# Exclusions\n", encoding="utf-8")
        bundle = self.base / "bundle-terms-entry-refused"
        result = self.run_bundle(copied, bundle)
        self.assert_bundle_refused(
            result, bundle, f"bundle refused: terms file inside the bundle tree: {relative}", machine_terms=1
        )

    def assert_bundle_refused(self, result, bundle, message, machine_terms=None, owned="none", domain_count=1):
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        if machine_terms is None:
            self.assertNotIn("bundle gate:", result.stdout)
        else:
            self.assertRegex(
                next(line for line in result.stdout.splitlines() if re.match(r"bundle gate: \d", line)), rf"^bundle gate: \d+ global terms, {machine_terms} terms from {domain_count} domain lists, owned: {owned}$"
            )
        self.assertIn(message + "\n", result.stdout)
        self.assertEqual(result.stderr, "")
        self.assertFalse(bundle.exists())

    def test_machine_clients_are_boolean(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        for name in installer.machine_names(REPO):
            with self.subTest(name=name):
                self.assertIsInstance(read_json_test(REPO / "machines" / f"{name}.json").get("client"), bool)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_rejects_invalid_owns(self):
        copied = self.copy_repo_without_local_machine_files("bundle-invalid-owns-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        for value in (1, True, "alpha", None, {}, [""], [" "], [1]):
            with self.subTest(value=value):
                machine["owns"] = value
                machine_path.write_text(json.dumps(machine), encoding="utf-8")
                bundle = self.base / "bundle-invalid-owns"
                result = self.run_bundle(copied, bundle)
                self.assert_bundle_refused(result, bundle, f"bundle refused: machines/{TEST_MACHINE}.json: owns must be a list of non-empty strings")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_owned_domains_are_not_applied(self):
        copied = self.copy_repo_without_local_machine_files("bundle-owned-repo", terms=False)
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["owns"] = ["alpha"]
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        folder = self.bundle_terms_file(copied).parent
        alpha_term = "domainprobe" + "alpha"
        beta_term = "domainprobe" + "beta"
        (folder / "alpha.txt").write_text(alpha_term + "\n", encoding="utf-8")
        (folder / "beta.txt").write_text(beta_term + "\n", encoding="utf-8")
        self.declare_bundle_domains(copied, ["beta"])
        skill = copied / "claude" / "skills" / "save" / "SKILL.md"
        original = skill.read_text(encoding="utf-8")
        skill.write_text(original + "\n" + alpha_term + "\n" + beta_term + "\n", encoding="utf-8")
        bundle = self.base / "bundle-owned"
        result = self.run_bundle(copied, bundle)
        self.assert_bundle_refused(result, bundle, "bundle refused: 1 hits", machine_terms=1, owned="alpha")
        self.assertIn(": " + beta_term + "\n", result.stdout)
        self.assertNotIn(": " + alpha_term + "\n", result.stdout)
        skill.write_text(original + "\n" + alpha_term + "\n", encoding="utf-8")
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertTrue((bundle / "INSTALL.md").is_file())
        record = next(line for line in (bundle / "INSTALL.md").read_text(encoding="utf-8").splitlines() if line.startswith("Bundle gate applied:"))
        self.assertRegex(record, r"^Bundle gate applied: \d+ global terms, 1 domain lists with 1 terms, fingerprints [0-9a-f]{8} \(owned: alpha\)$")
        self.assertNotIn("beta", record)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_refuses_when_every_domain_is_owned(self):
        copied = self.copy_repo_without_local_machine_files("bundle-all-owned-repo", terms=False)
        domain = "alpha"
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["owns"] = [domain]
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        (self.bundle_terms_file(copied).parent / f"{domain}.txt").write_text(domain + "\n", encoding="utf-8")
        bundle = self.base / "bundle-all-owned"
        result = self.run_bundle(copied, bundle)
        self.assert_bundle_refused(
            result, bundle,
            f"bundle refused: no domain list applies to {TEST_MACHINE} (every list on the builder is owned by it); a client bundle must exclude at least one other domain",
        )

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_audit_records_sorted_fingerprints_of_applied_bytes(self):
        copied = self.copy_repo_without_local_machine_files("bundle-fingerprints-repo", terms=False)
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["owns"] = ["alpha"]
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        folder = self.bundle_terms_file(copied).parent
        (folder / "alpha.txt").write_bytes(b"alpha\n")
        beta = "fingerprint" + "beta"
        gamma = "fingerprint" + "gamma"
        contents = {beta: ("# First list\r\n" + beta + "\r\n").encode("utf-8-sig"), gamma: ("# Second list\n" + gamma + "\n").encode("utf-8")}
        for domain, content in contents.items():
            (folder / f"{domain}.txt").write_bytes(content)
        self.declare_bundle_domains(copied, list(contents))
        bundle = self.base / "bundle-fingerprints"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        record = next(line for line in (bundle / "INSTALL.md").read_text(encoding="utf-8").splitlines() if line.startswith("Bundle gate applied:"))
        fingerprints = ", ".join(sorted(hashlib.sha256(content).hexdigest()[:8] for content in contents.values()))
        self.assertRegex(record, rf"^Bundle gate applied: \d+ global terms, 2 domain lists with 2 terms, fingerprints {fingerprints} \(owned: alpha\)$")
        for domain in contents:
            self.assertNotIn(domain, record)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_reports_ignored_domain_entries(self):
        copied = self.copy_repo_without_local_machine_files("bundle-ignored-domain-repo")
        ignored = "probe.txt.bak"
        (self.bundle_terms_file(copied).parent / ignored).write_bytes(b"\xff\xfe")
        bundle = self.base / "bundle-ignored-domain"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(result.stdout.count(f"bundle gate: ignoring {ignored} (not a .txt list)\n"), 1)
        self.assertRegex(result.stdout, r"bundle gate: \d+ global terms, 1 terms from 1 domain lists, owned: none")
        self.assertTrue((bundle / "INSTALL.md").is_file())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_refuses_missing_domain_owned_elsewhere(self):
        copied = self.copy_repo_without_local_machine_files("bundle-required-domain-repo")
        other = "domain-owner"
        self.declare_bundle_domains(copied, ["probe", "beta"])
        bundle = self.base / "bundle-required-domain"
        result = self.run_bundle(copied, bundle)
        missing = self.bundle_terms_file(copied).with_name("beta.txt")
        self.assert_bundle_refused(result, bundle, f"bundle refused: domain beta is owned by {other} but {missing} does not exist")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_ownership_lookup_ignores_case(self):
        copied = self.copy_repo_without_local_machine_files("bundle-domain-case-repo", terms=False)
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["owns"] = ["ALPHA"]
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        (copied / "machines" / "domain-owner.json").write_text(json.dumps({"owns": ["BETA"]}), encoding="utf-8")
        folder = self.bundle_terms_file(copied).parent
        (folder / "Alpha.txt").write_text("domainprobe" + "alpha\n", encoding="utf-8")
        (folder / "beta.txt").write_text("domainprobe" + "beta\n", encoding="utf-8")
        bundle = self.base / "bundle-domain-case"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertRegex(result.stdout, r"bundle gate: \d+ global terms, 1 terms from 1 domain lists, owned: ALPHA")
        self.assertRegex((bundle / "INSTALL.md").read_text(encoding="utf-8"), r"Bundle gate applied: \d+ global terms, 1 domain lists with 1 terms, fingerprints [0-9a-f]{8} \(owned: ALPHA\)")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_untracked_machine_cannot_require_domain(self):
        copied = self.copy_repo_without_local_machine_files("bundle-untracked-owner-repo")
        self.initialize_bundle_git(copied)
        (copied / "machines" / "untracked.json").write_text(json.dumps({"owns": ["missing"]}), encoding="utf-8")
        bundle = self.base / "bundle-untracked-owner"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertTrue((bundle / "INSTALL.md").is_file())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_staged_machine_does_not_change_ownership(self):
        copied = self.copy_repo_without_local_machine_files("bundle-staged-owner-repo")
        self.initialize_bundle_git(copied)
        (copied / "machines" / "staged.json").write_text(json.dumps({"owns": ["missing", "probe"]}), encoding="utf-8")
        result = subprocess.run(["git", "add", "machines/staged.json"], cwd=copied, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        bundle = self.base / "bundle-staged-owner"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertTrue((bundle / "INSTALL.md").is_file())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_repository_without_commit_refuses(self):
        copied = self.copy_repo_without_local_machine_files("bundle-no-commit-repo")
        for command in (["git", "init", "-q"], ["git", "add", "machines"]):
            result = subprocess.run(command, cwd=copied, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
        bundle = self.base / "bundle-no-commit"
        result = self.run_bundle(copied, bundle)
        self.assert_bundle_refused(result, bundle, f"bundle refused: {copied} has no commit to read machine ownership from")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_reads_committed_machine_with_bom(self):
        copied = self.copy_repo_without_local_machine_files("bundle-bom-machine-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["owns"] = ["alpha"]
        machine_path.write_bytes(json.dumps(machine).encode("utf-8-sig"))
        self.bundle_terms_file(copied).with_name("alpha.txt").write_text("domainprobe" + "alpha\n", encoding="utf-8")
        self.initialize_bundle_git(copied)
        bundle = self.base / "bundle-bom-machine"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertRegex(result.stdout, r"bundle gate: \d+ global terms, 1 terms from 1 domain lists, owned: alpha")
        self.assertTrue((bundle / "INSTALL.md").exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_refuses_dirty_machine_settings(self):
        copied = self.copy_repo_without_local_machine_files("bundle-dirty-settings-repo")
        self.initialize_bundle_git(copied)
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["health"] = "uncommitted setting"
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        bundle = self.base / "bundle-dirty-settings"
        result = self.run_bundle(copied, bundle)
        self.assert_bundle_refused(result, bundle, f"bundle refused: machines/{TEST_MACHINE}.json has uncommitted changes; commit them so the shipped file matches the ownership the gate applied")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_refuses_empty_domain_list(self):
        copied = self.copy_repo_without_local_machine_files("bundle-empty-domain-repo")
        path = self.bundle_terms_file(copied)
        for content in ("", "# Terms\n\n"):
            with self.subTest(content=content):
                path.write_text(content, encoding="utf-8")
                bundle = self.base / "bundle-empty-domain"
                result = self.run_bundle(copied, bundle)
                self.assert_bundle_refused(result, bundle, f"bundle refused: {path} holds no terms")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_unicode_capital_i_matches_itself(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        value = "\u0130stanbul" + "Bank"
        for prefix in ("", "substr:"):
            with self.subTest(prefix=prefix), contextlib.redirect_stdout(io.StringIO()) as stdout:
                terms = installer.parse_bundle_terms(prefix + value, "test")
                self.assertEqual(installer.bundle_gate([("probe.md", value.encode("utf-8"))], terms), 1)
                self.assertEqual(stdout.getvalue(), f"GATE probe.md:1: {value}\n")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_refuses_untracked_target(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        copied = self.copy_repo_without_local_machine_files("bundle-untracked-target-repo")
        self.initialize_bundle_git(copied)
        (copied / "machines" / "leak.json").write_text(json.dumps({"owns": ["probe"]}), encoding="utf-8")
        bundle = self.base / "bundle-untracked-target"
        options = {"bundle": "leak", "repo": copied, "home": self.bundle_home(copied), "out": bundle}
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(installer.build_bundle(options), 2)
        available = ", ".join(installer.tracked_machine_names(copied))
        self.assertEqual(stdout.getvalue(), f"bundle refused: machines/leak.json is not a tracked machine; available machines: {available}\n")
        self.assertFalse(bundle.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_uncommitted_owns_cannot_skip_domain(self):
        copied = self.copy_repo_without_local_machine_files("bundle-committed-owns-repo")
        self.initialize_bundle_git(copied)
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["owns"] = ["probe"]
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        term = self.bundle_terms_file(copied).read_text(encoding="utf-8").strip()
        skill = copied / "claude" / "skills" / "save" / "SKILL.md"
        with skill.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write("\n" + term + "\n")
        bundle = self.base / "bundle-committed-owns"
        result = self.run_bundle(copied, bundle)
        self.assert_bundle_refused(result, bundle, f"bundle refused: machines/{TEST_MACHINE}.json has uncommitted changes; commit them so the shipped file matches the ownership the gate applied")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_refuses_unowned_domain_list(self):
        copied = self.copy_repo_without_local_machine_files("bundle-unowned-repo")
        self.declare_bundle_domains(copied, [])
        bundle = self.base / "bundle-unowned"
        result = self.run_bundle(copied, bundle)
        self.assert_bundle_refused(result, bundle, f"bundle refused: domain list {self.bundle_terms_file(copied)} is owned by no machine; declare it in one machines/<name>.json owns list")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_accepts_domain_owned_by_multiple_machines(self):
        copied = self.copy_repo_without_local_machine_files("bundle-multiple-owners-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["owns"] = ["PROBE"]
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        shared_term = "domainprobe" + "shared"
        excluded_term = "domainprobe" + "excluded"
        self.bundle_terms_file(copied).write_text(shared_term + "\n", encoding="utf-8")
        self.bundle_terms_file(copied).with_name("beta.txt").write_text(excluded_term + "\n", encoding="utf-8")
        (copied / "machines" / "excluded-owner.json").write_text(json.dumps({"owns": ["beta"]}), encoding="utf-8")
        self.initialize_bundle_git(copied)
        skill = copied / "claude" / "skills" / "save" / "SKILL.md"
        original = skill.read_text(encoding="utf-8")
        for name, owned in ((TEST_MACHINE, "PROBE"), ("domain-owner", "probe")):
            with self.subTest(name=name), mock.patch.dict(globals(), TEST_MACHINE=name):
                bundle = self.base / f"bundle-multiple-owners-{name}"
                skill.write_text(original + "\n" + shared_term + "\n" + excluded_term + "\n", encoding="utf-8")
                result = self.run_bundle(copied, bundle)
                self.assert_bundle_refused(result, bundle, "bundle refused: 1 hits", machine_terms=1, owned=owned)
                self.assertIn(": " + excluded_term + "\n", result.stdout)
                self.assertNotIn(": " + shared_term + "\n", result.stdout)
                skill.write_text(original + "\n" + shared_term + "\n", encoding="utf-8")
                result = self.run_bundle(copied, bundle)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                self.assertTrue((bundle / "INSTALL.md").is_file())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_missing_shared_domain_names_all_owners(self):
        copied = self.copy_repo_without_local_machine_files("bundle-missing-shared-repo")
        self.declare_bundle_domains(copied, ["probe", "beta"])
        (copied / "machines" / "additional-owner.json").write_text(json.dumps({"owns": ["beta"]}), encoding="utf-8")
        bundle = self.base / "bundle-missing-shared"
        missing = self.bundle_terms_file(copied).with_name("beta.txt")
        message = f"domain beta is owned by additional-owner, domain-owner but {missing} does not exist"
        result = self.run_bundle(copied, bundle)
        self.assert_bundle_refused(result, bundle, "bundle refused: " + message)
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        with self.assertRaises(installer.BundleRefusal) as refusal:
            installer.all_bundle_terms(self.bundle_home(copied), repo=copied)
        self.assertEqual(str(refusal.exception), message)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_refuses_case_colliding_domain_files(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        copied = self.copy_repo_without_local_machine_files("bundle-collision-repo")
        path = self.bundle_terms_file(copied)
        collision = path.with_name("Probe.txt")
        original_iterdir = Path.iterdir

        def iterdir(directory):
            return iter([path, collision]) if directory == path.parent else original_iterdir(directory)

        bundle = self.base / "bundle-collision"
        options = {"bundle": TEST_MACHINE, "repo": copied, "home": self.bundle_home(copied), "out": bundle}
        with mock.patch.object(Path, "iterdir", iterdir), contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(installer.build_bundle(options), 2)
        self.assertIn(str(path), stdout.getvalue())
        self.assertIn(str(collision), stdout.getvalue())
        self.assertIn("have the same case-insensitive name", stdout.getvalue())
        self.assertNotIn("bundle gate:", stdout.getvalue())
        self.assertFalse(bundle.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_git_read_failures_are_named_refusals(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        copied = self.copy_repo_without_local_machine_files("bundle-git-failures-repo")
        (copied / ".git").mkdir()
        bundle = self.base / "bundle-git-failures"
        options = {"bundle": TEST_MACHINE, "repo": copied, "home": self.bundle_home(copied), "out": bundle}
        for command in ("ls-tree", "cat-file"):
            for failure in (OSError("git unavailable"), subprocess.CompletedProcess([], 1, "", "git failed")):
                with self.subTest(command=command, failure=failure):
                    def run(arguments, **kwargs):
                        if arguments[3] == "cat-file":
                            self.assertNotIn("text", kwargs)
                            self.assertIsInstance(kwargs["input"], bytes)
                        else:
                            self.assertEqual(kwargs["encoding"], "utf-8")
                            self.assertEqual(kwargs["errors"], "replace")
                        if arguments[3] == command:
                            if isinstance(failure, OSError):
                                raise failure
                            if command == "cat-file":
                                return subprocess.CompletedProcess([], failure.returncode, b"", failure.stderr.encode("utf-8"))
                            return failure
                        return subprocess.CompletedProcess(arguments, 0, f"machines/{TEST_MACHINE}.json\n", "")

                    with mock.patch.object(installer.subprocess, "run", side_effect=run), contextlib.redirect_stdout(io.StringIO()) as stdout:
                        self.assertEqual(installer.build_bundle(options), 2)
                    self.assertIn(f"bundle refused: {copied}:", stdout.getvalue())
                    if command == "cat-file":
                        self.assertIn(f"machines/{TEST_MACHINE}.json", stdout.getvalue())
                    self.assertNotIn("bundle gate:", stdout.getvalue())
                    self.assertFalse(bundle.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_refuses_existing_output(self):
        copied = self.copy_repo_without_local_machine_files("bundle-existing-output-repo")
        for name in ("bundle-existing.zip", "bundle-existing-directory"):
            with self.subTest(name=name):
                bundle = self.base / name
                if bundle.suffix == ".zip":
                    bundle.write_bytes(b"existing")
                    preserved = bundle
                else:
                    bundle.mkdir()
                    preserved = bundle / "existing.txt"
                    preserved.write_bytes(b"existing")
                result = self.run_bundle(copied, bundle)
                self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                self.assertIn(f"bundle refused: bundle output must not exist or must be empty: {bundle}\n", result.stdout)
                self.assertEqual(result.stderr, "")
                self.assertEqual(preserved.read_bytes(), b"existing")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_multiple_spaces_match_single_space(self):
        copied = self.copy_repo_without_local_machine_files("bundle-space-run-repo")
        term = "bundleprobe" + "  corp"
        self.bundle_terms_file(copied).write_text(term + "\n", encoding="utf-8")
        skill = copied / "claude" / "skills" / "save" / "SKILL.md"
        with skill.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write("\n" + term.replace("  ", " ") + "\n")
        bundle = self.base / "bundle-space-run"
        result = self.run_bundle(copied, bundle)
        self.assert_bundle_refused(result, bundle, "bundle refused: 1 hits", machine_terms=1)
        self.assertIn(": " + term.replace("  ", " ") + "\n", result.stdout)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_terms_strip_surrounding_whitespace(self):
        copied = self.copy_repo_without_local_machine_files("bundle-strip-repo")
        term = "bundleprobe" + " whitespace"
        for index, text in enumerate(("\t# Comment\n" + term, "\t\n" + term, term + "\t", "\tsubstr:\t" + term + "\t")):
            with self.subTest(text=text):
                self.bundle_terms_file(copied).write_text(text, encoding="utf-8")
                bundle = self.base / f"bundle-strip-{index}"
                result = self.run_bundle(copied, bundle)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                self.assertRegex(result.stdout, r"bundle gate: \d+ global terms, 1 terms from 1 domain lists, owned: none")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_missing_global_list_has_named_error(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        copied = self.copy_repo_without_local_machine_files("bundle-missing-global-repo")
        options = {"bundle": TEST_MACHINE, "repo": copied, "home": self.bundle_home(copied)}
        with mock.patch.object(installer, "__file__", str(copied / "install.py")), contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(installer.build_bundle(options), 2)
        self.assertEqual(stdout.getvalue(), "bundle refused: bundle-terms.txt is missing next to install.py\n")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_reads_tracked_json_once_and_merges_local_json(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        copied = self.copy_repo_without_local_machine_files("bundle-read-once-repo")
        (copied / "machines" / f"{TEST_MACHINE}.local.json").write_text(json.dumps({"harvest": False}), encoding="utf-8")
        bundle = self.base / "bundle-read-once"
        options = {"bundle": TEST_MACHINE, "repo": copied, "home": self.bundle_home(copied), "out": bundle, "dry_run": True}
        with (
            mock.patch.object(installer, "read_json", wraps=installer.read_json) as read,
            mock.patch.object(installer, "bundle_file_entries", wraps=installer.bundle_file_entries) as entries,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(installer.build_bundle(options), 0)
        target = copied / "machines" / f"{TEST_MACHINE}.json"
        self.assertEqual(read.call_args_list.count(mock.call(target)), 1)
        self.assertIs(entries.call_args.kwargs["harvest"], False)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_invalid_local_json_is_refused(self):
        for index, content in enumerate(('{"harvest": false,}', "[]", "null", '"text"')):
            with self.subTest(content=content):
                copied = self.copy_repo_without_local_machine_files(f"bundle-invalid-local-{index}-repo")
                relative = f"machines/{TEST_MACHINE}.local.json"
                (copied / relative).write_text(content, encoding="utf-8")
                bundle = self.base / f"bundle-invalid-local-{index}.zip"
                result = self.run_bundle(copied, bundle)
                self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                self.assertTrue(result.stdout.startswith(f"bundle refused: {relative}:"), result.stdout)
                self.assertFalse(bundle.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_local_harvest_false_omits_export_tooling(self):
        copied = self.copy_repo_without_local_machine_files("bundle-local-harvest-repo")
        (copied / "machines" / f"{TEST_MACHINE}.local.json").write_text(json.dumps({"harvest": False}), encoding="utf-8")
        bundle = self.base / "bundle-local-harvest.zip"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        with zipfile.ZipFile(bundle) as archive:
            names = archive.namelist()
            instructions = archive.read("INSTALL.md").decode("utf-8")
        self.assertNotIn("tools/harvest.py", names)
        self.assertFalse(any(name.startswith("claude/skills/harvest/") for name in names))
        self.assertNotIn("harvest", instructions)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_local_owns_cannot_skip_domain(self):
        copied = self.copy_repo_without_local_machine_files("bundle-local-owns-repo")
        (copied / "machines" / f"{TEST_MACHINE}.local.json").write_text(json.dumps({"owns": ["probe"]}), encoding="utf-8")
        term = self.bundle_terms_file(copied).read_text(encoding="utf-8")
        skill = copied / "claude" / "skills" / "save" / "SKILL.md"
        with skill.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write("\n" + term)
        bundle = self.base / "bundle-local-owns"
        result = self.run_bundle(copied, bundle)
        self.assert_bundle_refused(result, bundle, "bundle refused: 1 hits", machine_terms=1)

        self.assertIn(f"bundle gate: ignoring owns in machines/{TEST_MACHINE}.local.json (ownership is read from the committed machines/{TEST_MACHINE}.json)\n", result.stdout)

    def test_install_does_not_validate_owns(self):
        copied = self.copy_repo_without_local_machine_files("install-invalid-owns-repo")
        for index, value in enumerate((None, "probe", [""], [" "], [1])):
            with self.subTest(value=value):
                local = copied / "machines" / f"{TEST_MACHINE}.local.json"
                local.write_text(json.dumps({"owns": value}), encoding="utf-8")
                home = self.new_home(f"install-invalid-owns-{index}")
                result = self.run_install(home, copied)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                self.assertTrue((home / ".claude" / "local" / "machine.json").exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_machine_terms_punctuation(self):
        copied = self.copy_repo_without_local_machine_files("bundle-punctuation-repo")
        skill = copied / "claude" / "skills" / "save" / "SKILL.md"
        original = skill.read_text(encoding="utf-8")
        line_number = len((original + "\n").splitlines()) + 1
        for term, prefix, suffix in (
            ("." + "acme", "mail", ".com"),
            ("@" + "acme", "someone", ".io"),
            ("(" + "internal" + ")", "prefix", "suffix"),
        ):
            for content in (term.upper(), prefix + term.upper() + suffix):
                with self.subTest(term=term, content=content):
                    self.bundle_terms_file(copied).write_text(term + "\n", encoding="utf-8")
                    skill.write_text(original + "\n" + content + "\n", encoding="utf-8")
                    bundle = self.base / "bundle-punctuation"
                    result = self.run_bundle(copied, bundle)
                    self.assert_bundle_refused(result, bundle, "bundle refused: 1 hits", machine_terms=1)
                    self.assertIn(f"GATE claude/skills/save/SKILL.md:{line_number}: {term}\n", result.stdout)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_rejects_empty_substring(self):
        copied = self.copy_repo_without_local_machine_files("bundle-empty-substring-repo")
        relative = str(self.bundle_terms_file(copied))
        for term in ("substr:", "SUBSTR: "):
            with self.subTest(term=term):
                Path(relative).write_text("# Exclusions\n\n" + term + "\n", encoding="utf-8")
                bundle = self.base / "bundle-empty-substring"
                result = self.run_bundle(copied, bundle)
                self.assert_bundle_refused(result, bundle, f"bundle refused: {relative}:3: empty term")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_rejects_nested_global_terms_file(self):
        copied = self.copy_repo_without_local_machine_files("bundle-nested-terms-repo")
        relative = "templates/bundle-terms.txt"
        (copied / relative).write_text("# Exclusions\n", encoding="utf-8")
        bundle = self.base / "bundle-nested-terms"
        result = self.run_bundle(copied, bundle)
        self.assert_bundle_refused(
            result, bundle, f"bundle refused: terms file inside the bundle tree: {relative}", machine_terms=1
        )

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_rejects_domain_tree_entries(self):
        for index, relative in enumerate((
            "claude/skills/x/bundle-terms/probe.txt",
            "claude/skills/x/bundle-terms.txt/probe.txt",
            "claude/skills/x/draftbundle-terms.txt",
            "claude/skills/x/Acme.Bundle-Terms.TXT",
            "claude/skills/x/Bundle-Terms/probe.txt",
            "templates/bundle-terms-draft.txt",
        )):
            with self.subTest(relative=relative):
                copied = self.copy_repo_without_local_machine_files(f"bundle-domain-entry-{index}-repo")
                path = copied / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("# Draft terms\n", encoding="utf-8")
                bundle = self.base / f"bundle-domain-entry-{index}"
                result = self.run_bundle(copied, bundle)
                self.assert_bundle_refused(
                    result, bundle, f"bundle refused: terms file inside the bundle tree: {relative}", machine_terms=1
                )

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_skips_cached_domain_files(self):
        copied = self.copy_repo_without_local_machine_files("bundle-cached-domain-repo")
        relative = "claude/skills/x/__pycache__/bundle-terms/probe.txt"
        path = copied / relative
        path.parent.mkdir(parents=True)
        path.write_bytes(b"\xff\xfe")
        bundle = self.base / "bundle-cached-domain"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertFalse((bundle / relative).exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_terms_open_errors_are_refused(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        copied = self.copy_repo_without_local_machine_files("bundle-open-error-repo")
        bundle = self.base / "bundle-open-error"
        options = {"bundle": TEST_MACHINE, "repo": copied, "home": self.bundle_home(copied), "out": bundle, "dry_run": False}
        original_open = Path.open
        for path in (self.bundle_terms_file(copied), REPO / "bundle-terms.txt"):
            for error_type in (PermissionError, FileNotFoundError, IsADirectoryError, OSError):
                with self.subTest(path=path, error_type=error_type):
                    def open_file(source, *args, **kwargs):
                        if source == path:
                            raise error_type("blocked")
                        return original_open(source, *args, **kwargs)

                    with (
                        mock.patch.object(Path, "open", autospec=True, side_effect=open_file),
                        contextlib.redirect_stdout(io.StringIO()) as stdout,
                    ):
                        code = installer.build_bundle(options)
                    result = subprocess.CompletedProcess([], code, stdout.getvalue(), "")
                    self.assert_bundle_refused(result, bundle, f"bundle refused: {path}: blocked")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_directory_named_as_domain_is_refused(self):
        copied = self.copy_repo_without_local_machine_files("bundle-directory-domain-repo")
        path = self.bundle_terms_file(copied).with_name("directory.txt")
        path.mkdir()
        bundle = self.base / "bundle-directory-domain"
        result = self.run_bundle(copied, bundle)
        message = result.stdout.strip()
        self.assertTrue(message.startswith(f"bundle refused: {path}: "), message)
        self.assert_bundle_refused(result, bundle, message)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_hash_term_is_not_a_comment(self):
        copied = self.copy_repo_without_local_machine_files("bundle-hash-term-repo")
        term = "#" + "client-alpha"
        self.bundle_terms_file(copied).write_text("# Comment\n## Heading\n#\nterm:" + term + "\n", encoding="utf-8")
        skill = copied / "claude" / "skills" / "save" / "SKILL.md"
        with skill.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write("\n" + term + "\n")
        bundle = self.base / "bundle-hash-term"
        result = self.run_bundle(copied, bundle)
        self.assert_bundle_refused(result, bundle, "bundle refused: 1 hits", machine_terms=1)
        self.assertIn(": " + term + "\n", result.stdout)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_unicode_line_separator_splits_terms(self):
        copied = self.copy_repo_without_local_machine_files("bundle-line-separator-repo")
        first = "domainprobe" + "first"
        second = "domainprobe" + "second"
        self.bundle_terms_file(copied).write_text(first + "\u2028" + second, encoding="utf-8")
        skill = copied / "claude" / "skills" / "save" / "SKILL.md"
        with skill.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write("\n" + first + "\u2028" + second + "\n")
        bundle = self.base / "bundle-line-separator"
        result = self.run_bundle(copied, bundle)
        self.assert_bundle_refused(result, bundle, "bundle refused: 2 hits", machine_terms=2)
        self.assertEqual(result.stdout.count("GATE claude/skills/save/SKILL.md:"), 2)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_rejects_non_utf8_machine_terms(self):
        copied = self.copy_repo_without_local_machine_files("bundle-encoding-repo")
        relative = str(self.bundle_terms_file(copied))
        Path(relative).write_text("bundleprobe" + " exclusion\n", encoding="utf-16")
        bundle = self.base / "bundle-encoding"
        result = self.run_bundle(copied, bundle)
        self.assert_bundle_refused(result, bundle, f"bundle refused: {relative}: is not UTF-8")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_rejects_control_characters(self):
        copied = self.copy_repo_without_local_machine_files("bundle-control-repo")
        terms_path = self.bundle_terms_file(copied)
        for content in (
            "acme\n".encode("utf-16-le"),
            "ac\u200bme\n".encode("utf-8"),
            b"substr:ac\x00me\n",
            "ac\u00a0me\n".encode("utf-8"),
            b"ac\tme\n",
        ):
            with self.subTest(content=content):
                terms_path.write_bytes(content)
                bundle = self.base / "bundle-control"
                result = self.run_bundle(copied, bundle)
                self.assert_bundle_refused(
                    result, bundle, f"bundle refused: {terms_path}:1: term contains a control or separator character"
                )

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_deduplicates_global_and_machine_terms(self):
        copied = self.copy_repo_without_local_machine_files("bundle-dedupe-repo")
        term = "fl" + "eet"
        self.bundle_terms_file(copied).write_text(term + "\n" + term + "\n", encoding="utf-8")
        skill = copied / "claude" / "skills" / "save" / "SKILL.md"
        with skill.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write("\n" + term + "\n")
        bundle = self.base / "bundle-dedupe"
        result = self.run_bundle(copied, bundle)
        self.assert_bundle_refused(result, bundle, "bundle refused: 1 hits", machine_terms=0)
        self.assertEqual(result.stdout.count("GATE claude/skills/save/SKILL.md:"), 1)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_substring_collapses_spaces(self):
        copied = self.copy_repo_without_local_machine_files("bundle-substring-spaces-repo")
        term = "acme" + " corp"
        self.bundle_terms_file(copied).write_text("substr:" + term.replace(" ", "  ") + "\n", encoding="utf-8")
        skill = copied / "claude" / "skills" / "save" / "SKILL.md"
        original = skill.read_text(encoding="utf-8")
        skill.write_text(original + "\n" + term + "\n", encoding="utf-8")
        bundle = self.base / "bundle-substring-spaces"
        result = self.run_bundle(copied, bundle)
        self.assert_bundle_refused(result, bundle, "bundle refused: 1 hits", machine_terms=1)
        self.assertIn(": " + term + "\n", result.stdout)
        skill.write_text(original + "\n" + term.replace(" ", "  ") + "\n", encoding="utf-8")
        result = self.run_bundle(copied, bundle)
        self.assert_bundle_refused(result, bundle, "bundle refused: 1 hits", machine_terms=1)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_deduplicated_counts_match_gate_patterns(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        copied = self.copy_repo_without_local_machine_files("bundle-pattern-counts-repo")
        term = "countprobe" + "acme"
        global_term = "globalprobe" + "acme"
        self.bundle_terms_file(copied).write_text(term + "\n" + term + "\n" + global_term + "\n", encoding="utf-8")
        second = self.bundle_terms_file(copied).with_name("second.txt")
        second.write_text(term + "\n", encoding="utf-8")
        self.declare_bundle_domains(copied, ["probe", "second"])
        bundle = self.base / "bundle-pattern-counts"
        options = {"bundle": TEST_MACHINE, "repo": copied, "home": self.bundle_home(copied), "out": bundle, "dry_run": False}
        with (
            mock.patch.object(installer, "bundle_forbidden_terms", return_value=installer.parse_bundle_terms(global_term + "\n" + global_term, "test")),
            mock.patch.object(installer, "bundle_gate", wraps=installer.bundle_gate) as gate,
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            self.assertEqual(installer.build_bundle(options), 0)
        self.assertIn("bundle gate: 1 global terms, 1 terms from 2 domain lists, owned: none\n", stdout.getvalue())
        self.assertEqual(len(gate.call_args.args[1]), 2)
        self.assertIn("Bundle gate applied: 1 global terms, 2 domain lists with 1 terms,", (bundle / "INSTALL.md").read_text(encoding="utf-8"))
        report = mock.Mock()
        with mock.patch.object(installer, "bundle_forbidden_terms", return_value=installer.parse_bundle_terms(global_term + "\n" + global_term, "test")):
            terms = installer.all_bundle_terms(self.bundle_home(copied), report=report)
        report.assert_called_once_with(1, 1, 2)
        self.assertEqual(len(terms), 2)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_equivalent_space_patterns_share_one_hit_and_count(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        copied = self.copy_repo_without_local_machine_files("bundle-equivalent-spaces-repo")
        term = "acme" + " corp"
        self.bundle_terms_file(copied).write_text(term.replace(" ", "  ") + "\n", encoding="utf-8")
        skill = copied / "claude" / "skills" / "save" / "SKILL.md"
        original = skill.read_text(encoding="utf-8")
        skill.write_text(original + "\n" + term + "\n", encoding="utf-8")
        bundle = self.base / "bundle-equivalent-spaces"
        options = {"bundle": TEST_MACHINE, "repo": copied, "home": self.bundle_home(copied), "out": bundle, "dry_run": False}
        with mock.patch.object(installer, "bundle_forbidden_terms", return_value=installer.parse_bundle_terms(term, "test")):
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(installer.build_bundle(options), 2)
            self.assertIn("bundle gate: 1 global terms, 0 terms from 1 domain lists, owned: none\n", stdout.getvalue())
            self.assertEqual(stdout.getvalue().count("GATE "), 1)
            self.assertIn("bundle refused: 1 hits\n", stdout.getvalue())
            self.assertFalse(bundle.exists())
            skill.write_text(original, encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(installer.build_bundle(options), 0)
        self.assertIn("Bundle gate applied: 1 global terms, 1 domain lists with 0 terms,", (bundle / "INSTALL.md").read_text(encoding="utf-8"))

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_dedupe_collapses_identical_patterns_across_kinds(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        terms = installer.parse_bundle_terms("(probe)\nsubstr:(probe)\n", "test")
        self.assertEqual(terms[0][1].pattern, terms[1][1].pattern)
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            hits = installer.bundle_gate([("probe.md", b"(probe)\n")], installer.dedupe_terms(terms))
        self.assertEqual(hits, 1)
        self.assertEqual(stdout.getvalue(), "GATE probe.md:1: (probe)\n")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_dedupe_keeps_distinct_pattern_text(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        terms = installer.parse_bundle_terms("Acme\nacme\nStra\u00dfe\nStrasse\nsubstr:ACME\n", "test")
        self.assertEqual([value for value, pattern in installer.dedupe_terms(terms)], ["Acme", "acme", "Stra\u00dfe", "Strasse", "ACME"])

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_rejects_malformed_machine_json(self):
        copied = self.copy_repo_without_local_machine_files("bundle-malformed-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        for content in ("{bad json", "[1,2]", "null", "1"):
            with self.subTest(content=content):
                machine_path.write_text(content, encoding="utf-8")
                bundle = self.base / "bundle-malformed"
                result = self.run_bundle(copied, bundle)
                message = result.stdout.splitlines()[-1]
                self.assertTrue(message.startswith(f"bundle refused: machines/{TEST_MACHINE}.json: is not a JSON object ("), message)
                self.assertTrue(message.endswith(")"), message)
                self.assert_bundle_refused(result, bundle, message)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_copies_share_builder_home(self):
        first = self.copy_repo_without_local_machine_files("bundle-shared-first-repo")
        second = self.copy_repo_without_local_machine_files("bundle-shared-second-repo", terms=False)
        self.declare_bundle_domains(second, ["probe"])
        for copied in (first, second):
            with self.subTest(copied=copied):
                self.assertFalse(list((copied / "machines").glob("*.bundle-terms.txt")))
                bundle = self.base / (copied.name + "-bundle")
                result = self.run_bundle(copied, bundle, home=self.bundle_home(first))
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                self.assertRegex(result.stdout, r"bundle gate: \d+ global terms, 1 terms from 1 domain lists, owned: none")
                self.assertTrue((bundle / "INSTALL.md").is_file())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_tracked_machine_owns_schema(self):
        result = subprocess.run(["git", "ls-files", "machines/*.json"], cwd=REPO, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.strip())
        for relative in result.stdout.splitlines():
            with self.subTest(relative=relative):
                owns = read_json_test(REPO / relative).get("owns", [])
                self.assertIsInstance(owns, list)
                self.assertTrue(all(isinstance(domain, str) and domain.strip() for domain in owns))

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_gate_refuses(self):
        copied = self.copy_repo_without_local_machine_files("bundle-gate-repo")
        skill = copied / "claude" / "skills" / "save" / "SKILL.md"
        with skill.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write("This mentions the " + "fl" + "eet.\n")
        bundle = self.base / "bundle-refused"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn("GATE claude/skills/save/SKILL.md:", result.stdout)
        self.assertIn("bundle refused: 1 hits", result.stdout)
        self.assertFalse(bundle.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_gate_scans_all_text_entries(self):
        copied = self.copy_repo_without_local_machine_files("bundle-text-gate-repo")
        skill = copied / "claude" / "skills" / "save"
        (skill / "data.yaml").write_text(
            "fleeting\n" + "fl" + "eet\n", encoding="utf-8"
        )
        (skill / "NOTICE").write_text(
            "Other  " + "machines\n", encoding="utf-8"
        )
        substring_term = "bundleprobe" + "fragment"
        with self.bundle_terms_file(copied).open("a", encoding="utf-8") as terms:
            terms.write(f"substr:{substring_term}\n")
        (skill / "account.txt").write_text(
            "prefix" + substring_term.upper() + "suffix\n", encoding="utf-8"
        )
        bundle = self.base / "bundle-text-refused"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertNotIn("GATE claude/skills/save/data.yaml:1:", result.stdout)
        self.assertIn("GATE claude/skills/save/data.yaml:2:", result.stdout)
        self.assertIn("GATE claude/skills/save/NOTICE:1:", result.stdout)
        self.assertIn("GATE claude/skills/save/account.txt:1:", result.stdout)
        self.assertIn("bundle refused: 3 hits", result.stdout)
        self.assertFalse(bundle.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_gate_rejects_binary(self):
        copied = self.copy_repo_without_local_machine_files("bundle-binary-gate-repo")
        path = copied / "claude" / "skills" / "save" / "data.bin"
        path.write_bytes(b"\xff\xfe")
        bundle = self.base / "bundle-binary-refused"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn(
            "GATE claude/skills/save/data.bin: binary or non-UTF-8 content",
            result.stdout,
        )
        self.assertFalse(bundle.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_zip_carries_manifest(self):
        copied = self.copy_repo_without_local_machine_files("manifest-bundle-repo")
        bundle = self.base / "manifest-bundle.zip"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        with zipfile.ZipFile(bundle) as archive:
            names = sorted(info.filename for info in archive.infolist() if not info.is_dir())
            manifest = archive.read("MANIFEST.txt")
        self.assertEqual(manifest, ("\n".join(names) + "\n").encode("utf-8"))
        directory = self.base / "manifest-bundle-directory"
        result = self.run_bundle(copied, directory)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual((directory / "MANIFEST.txt").read_bytes(), manifest)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_publish_has_no_manifest(self):
        copied = self.copy_repo_without_local_machine_files("manifest-publish-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine.update(publish=True, harvest=False, plan_tools=False)
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        for output in (self.base / "manifest-publish.zip", self.base / "manifest-publish-directory"):
            result = self.run_bundle(copied, output)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            self.assertIn("(105 files)", result.stdout)
            if output.suffix == ".zip":
                with zipfile.ZipFile(output) as archive:
                    self.assertNotIn("MANIFEST.txt", archive.namelist())
            else:
                self.assertFalse((output / "MANIFEST.txt").exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_addon_zip_carries_manifest(self):
        copied = self.copy_repo_without_local_machine_files("manifest-addon-repo")
        addon = self.base / "manifest-addon.zip"
        result = self.run_addon(copied, addon)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        with zipfile.ZipFile(addon) as archive:
            names = sorted(info.filename for info in archive.infolist() if not info.is_dir())
            manifest = archive.read("MANIFEST-addon-daily.txt")
        self.assertEqual(len(names), 5)
        self.assertEqual(manifest, ("\n".join(names) + "\n").encode("utf-8"))
        directory = self.base / "manifest-addon-directory"
        result = self.run_addon(copied, directory)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual((directory / "MANIFEST-addon-daily.txt").read_bytes(), manifest)

    def unpack_fixture(self, name):
        copied = self.copy_repo_without_local_machine_files(name + "-repo")
        local_relative = f"machines/{TEST_MACHINE}.local.md"
        (copied / local_relative).write_text("Release local fixture.\n", encoding="utf-8")
        skill = copied / "claude" / "skills" / "unpack-probe"
        skill.mkdir()
        (skill / "SKILL.md").write_text("Release skill fixture.\n", encoding="utf-8")
        first = self.base / (name + "-first.zip")
        result = self.run_bundle(copied, first)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        target = self.base / (name + "-target")
        with zipfile.ZipFile(first) as archive:
            archive.extractall(target)
            previous = archive.read("MANIFEST.txt").decode("utf-8").splitlines()
        users = {
            "HANDOFF-2026-01-01-x.md": b"User handoff.\n",
            ".scratch/note.txt": b"User scratch.\n",
            "bundles/old.zip": b"User bundle.\n",
            "inbox/x.md": b"User inbox.\n",
        }
        for relative, content in users.items():
            path = target / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        (target / local_relative).write_bytes(b"Edited local marker.\n")
        shutil.rmtree(skill)
        second = self.base / (name + "-second.zip")
        result = self.run_bundle(copied, second)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return target, first, second, previous, users, local_relative

    def run_unpack(self, archive, target, extra=None):
        return subprocess.run(
            [sys.executable, str(REPO / "install.py"), "--unpack", str(archive), "--repo", str(target), *(extra or [])],
            capture_output=True, text=True, check=False,
        )

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_unpack_replaces_release_and_keeps_user_files(self):
        target, first, second, previous, users, local_relative = self.unpack_fixture("unpack-release")
        before = {relative: (target / relative).read_bytes() for relative in previous}
        result = self.run_unpack(second, target)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        with zipfile.ZipFile(second) as archive:
            manifest = archive.read("MANIFEST.txt")
            current = manifest.decode("utf-8").splitlines()
            local_content = archive.read(local_relative)
            unchanged = sum(before.get(relative) == archive.read(relative) for relative in current)
        removed = set(previous) - set(current)
        for relative in removed:
            self.assertFalse((target / relative).exists(), relative)
        self.assertFalse((target / "claude/skills/unpack-probe").exists())
        for relative, content in users.items():
            self.assertEqual((target / relative).read_bytes(), content)
        self.assertEqual((target / local_relative).read_bytes(), local_content)
        backups = list((target / ".scratch").glob("unpack-backup-*/" + local_relative))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), b"Edited local marker.\n")
        self.assertEqual((target / "MANIFEST.txt").read_bytes(), manifest)
        backed_up = sum(relative.casefold().endswith(".local.md") for relative in current)
        self.assertEqual(result.stdout.splitlines()[-1], f"unpacked {second} into {target}: {len(current) - unchanged} written, {unchanged} unchanged, {len(removed)} removed, {backed_up} backed up; next: python install.py --machine {TEST_MACHINE}")
        others = sum(relative.split("/")[0] not in {".scratch", "bundles", "inbox"} for relative in users)
        self.assertIn(f"kept {others} other files outside the user folders", result.stdout)
        actions = [line for line in result.stdout.splitlines() if line.startswith("ACTION")]
        self.assertIn(str(target / "MANIFEST.txt"), actions[-1])
        removal_index = next(index for index, line in enumerate(actions) if "(removed)" in line)
        self.assertFalse(any("(written)" in line for line in actions[removal_index:-1]))
        local_mtime = (target / local_relative).stat().st_mtime_ns
        mtimes = {relative: (target / relative).stat().st_mtime_ns for relative in current}
        repeated = self.run_unpack(second, target)
        self.assertEqual(repeated.returncode, 0, repeated.stderr or repeated.stdout)
        self.assertIn(str(target / local_relative) + "  (unchanged)", repeated.stdout)
        self.assertIn(f"0 written, {len(current)} unchanged, 0 removed, 0 backed up", repeated.stdout.splitlines()[-1])
        self.assertEqual((target / local_relative).stat().st_mtime_ns, local_mtime)
        self.assertEqual({relative: (target / relative).stat().st_mtime_ns for relative in current}, mtimes)
        self.assertEqual(list((target / ".scratch").glob("unpack-backup-*/" + local_relative)), backups)
        repeated_dry = self.run_unpack(second, target, ["--dry-run"])
        self.assertEqual(repeated_dry.returncode, 0, repeated_dry.stderr or repeated_dry.stdout)
        self.assertIn("(would leave unchanged)", repeated_dry.stdout)
        self.assertIn(f"0 written, {len(current)} unchanged, 0 removed, 0 backed up", repeated_dry.stdout.splitlines()[-1])
        self.assertEqual({relative: (target / relative).stat().st_mtime_ns for relative in current}, mtimes)
        protected = (
            ".SCRATCH/retired.txt", "BuNdLeS/retired.txt", "inbox/retired.txt",
            "transcripts/retired.txt", "data/retired.txt", "daily/retired.txt",
            "evals/retired.txt", ".claude/retired.txt", "nested/__pycache__/retired.txt",
            "machines/probe.local.md", "machines/probe.local.json", "nested/probe.local.json",
            "nested/HANDOFF-retired.md", "nested/pr-review-findings.json", "auto-trail.tsv", "nested/retired.PYC",
        )
        dropped = ("evals/README.md", "nested/ordinary.local.md")
        for relative in (*protected, *dropped):
            path = target / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"Retired fixture.\n")
        addon_manifest = "MANIFEST-addon-fixture.txt"
        (target / addon_manifest).write_text("\n".join(sorted([addon_manifest, *protected, *dropped])) + "\n", encoding="utf-8")
        addon = self.base / "unpack-protected-addon.zip"
        with zipfile.ZipFile(addon, "w") as archive:
            archive.writestr("ADDON.md", "Addon fixture.\n")
            archive.writestr(addon_manifest, "ADDON.md\n" + addon_manifest + "\n")
        result = self.run_unpack(addon, target)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        for relative in protected:
            with self.subTest(protected=relative):
                self.assertEqual((target / relative).read_bytes(), b"Retired fixture.\n")
        for relative in dropped:
            self.assertFalse((target / relative).exists())
        self.assertEqual(result.stdout.count("(kept (user file))"), len(protected))
        self.assertIn(f"{len(dropped)} removed, 0 backed up", result.stdout.splitlines()[-1])
        self.assertEqual(list((target / ".scratch").glob("unpack-backup-*/" + local_relative)), backups)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_unpack_dry_run_writes_nothing(self):
        target, first, second, previous, users, local_relative = self.unpack_fixture("unpack-dry")
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        for relative in ("claude/CLAUDE.md", "claude/keybindings.json"):
            (target / relative).write_bytes(b"Old release interruption fixture.\n")
        before = installer.tree_snapshot(target)
        result = self.run_unpack(second, target, ["--dry-run"])
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(installer.tree_snapshot(target), before)
        self.assertIn("(would remove)", result.stdout)
        self.assertIn("(would back up)", result.stdout)
        self.assertIn("(would write)", result.stdout)
        self.assertFalse(list((target / ".scratch").glob("unpack-backup-*")))
        visited = []
        original_walk = os.walk

        def observed_walk(root):
            for record in original_walk(root):
                visited.append(Path(record[0]).relative_to(target).parts)
                yield record

        with mock.patch.object(installer.os, "walk", side_effect=observed_walk), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(installer.main(["--unpack", str(second), "--repo", str(target), "--dry-run"]), 0)
        excluded = {".git", ".scratch", "bundles", "inbox", "transcripts", "data", "daily", "__pycache__"}
        self.assertFalse(any(parts and parts[0].casefold() in excluded for parts in visited))
        self.assertFalse(any(part.casefold() in {".git", "__pycache__"} for parts in visited for part in parts))
        self.assertEqual(installer.tree_snapshot(target), before)
        replacements = []
        original_replace = os.replace

        def interrupted_replace(source, destination):
            replacements.append(Path(destination))
            if len(replacements) == 2:
                raise OSError("Interrupted replacement fixture")
            return original_replace(source, destination)

        old_manifest = (target / "MANIFEST.txt").read_bytes()
        with mock.patch.object(installer.os, "replace", side_effect=interrupted_replace), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(installer.main(["--unpack", str(second), "--repo", str(target)]), 2)
        self.assertEqual(len(replacements), 2)
        self.assertEqual(replacements[1].read_bytes(), before[replacements[1].relative_to(target).as_posix()])
        self.assertEqual((target / "MANIFEST.txt").read_bytes(), old_manifest)
        self.assertTrue((target / "claude/skills/unpack-probe/SKILL.md").is_file())
        self.assertFalse(list(target.rglob("*.tmp")))
        recovered = self.run_unpack(second, target)
        self.assertEqual(recovered.returncode, 0, recovered.stderr or recovered.stdout)
        self.assertFalse((target / "claude/skills/unpack-probe").exists())

    def test_unpack_write_file_mode_policy(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        cases = (
            ("posix", True, 0o751, 0o100666, 0o751),
            ("posix", True, 0o640, 0o100777, 0o640),
            ("posix", False, 0, 0o100100, 0o751),
            ("posix", False, 0, 0o100001, 0o751),
            ("posix", False, 0, 0o100666, None),
            ("posix", False, 0, 0, None),
            ("nt", True, 0o751, 0o100777, None),
        )
        for platform, exists, current_mode, zip_mode, expected in cases:
            with self.subTest(platform=platform, exists=exists, current_mode=current_mode, zip_mode=zip_mode):
                destination = mock.Mock()
                destination.name = "mode-fixture.txt"
                destination.exists.return_value = exists
                destination.stat.return_value = mock.Mock(st_mode=0o100000 | current_mode)
                temporary = destination.with_name.return_value
                temporary.stat.return_value = mock.Mock(st_mode=0o100640)
                with mock.patch.object(installer.os, "name", platform), mock.patch.object(installer.os, "replace") as replace:
                    installer.unpack_write_file(destination, b"Mode fixture.\n", zip_mode)
                    replace.assert_called_once_with(temporary, destination)
                temporary.write_bytes.assert_called_once_with(b"Mode fixture.\n")
                if expected is None:
                    temporary.chmod.assert_not_called()
                else:
                    temporary.chmod.assert_called_once_with(expected)
                temporary.unlink.assert_called_once_with(missing_ok=True)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_unpack_manifest_metadata_is_lenient(self):
        target, first, second, previous, users, local_relative = self.unpack_fixture("unpack-metadata")
        owner = "MaNiFeSt-AdDoN-FiXtUrE.TxT"
        owned_relative = "ordinary-owned.txt"
        (target / owned_relative).write_bytes(b"Owned fixture.\n")
        previous_path = target / "MANIFEST.txt"
        previous_path.write_bytes(("\n".join([*previous, "", "../escape-previous.txt", owned_relative]) + "\n").encode("utf-8"))
        (target / owner).write_bytes(("\n".join(["", "../escape-owner.txt", owned_relative, owned_relative, owner]) + "\n").encode("utf-8"))
        unknown = {**users, "manifest-notes.txt": b"claude/skills/unpack-probe/SKILL.md\n"}
        for directory in (".scratch", "bundles", "inbox", "transcripts", "data", "daily"):
            unknown[f"{directory}/count-probe.txt"] = b"Top level user folder.\n"
            unknown[f"project/{directory}/count-probe.txt"] = b"Nested ordinary folder.\n"
        for relative in ("project/.git/count-probe.txt", "project/cache/__pycache__/count-probe.txt", "__pycache__/count-probe.txt"):
            unknown[relative] = b"Excluded at every depth.\n"
        for relative, content in unknown.items():
            path = target / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        before = installer.tree_snapshot(target)
        dry = self.run_unpack(second, target, ["--dry-run"])
        self.assertEqual(dry.returncode, 0, dry.stderr or dry.stdout)
        self.assertEqual(installer.tree_snapshot(target), before)
        self.assertIn("(would read other manifest)", dry.stdout)
        self.assertEqual(dry.stdout.count("ignoring line"), 4)
        result = self.run_unpack(second, target)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        for line_number in (len(previous) + 1, len(previous) + 2):
            self.assertIn(f"note: {previous_path}: ignoring line {line_number}", result.stdout)
        for line_number in (1, 2):
            self.assertIn(f"note: {target / owner}: ignoring line {line_number}", result.stdout)
        self.assertEqual(result.stdout.count("ignoring line"), 4)
        self.assertNotIn(str(target / "manifest-notes.txt"), result.stdout)
        self.assertIn(f"(kept (owned by {owner}))", result.stdout)
        self.assertEqual((target / owned_relative).read_bytes(), b"Owned fixture.\n")
        self.assertFalse((target / "claude/skills/unpack-probe").exists())
        for relative, content in unknown.items():
            self.assertEqual((target / relative).read_bytes(), content)
        excluded = {".git", ".scratch", "bundles", "inbox", "transcripts", "data", "daily", "__pycache__"}
        others = sum(
            relative.split("/")[0].casefold() not in excluded
            and not any(part.casefold() in {".git", "__pycache__"} for part in relative.split("/")[:-1])
            for relative in unknown
        )
        self.assertIn(f"kept {others} other files outside the user folders", result.stdout)
        strict = self.base / "unpack-strict-manifest.zip"
        manifest = "MANIFEST-addon-strict.txt"
        with zipfile.ZipFile(strict, "w") as archive:
            archive.writestr("ADDON.md", b"Addon fixture.\n")
            archive.writestr(manifest, "\n".join(["ADDON.md", manifest, "", "../escape-zip.txt"]) + "\n")
        before = installer.tree_snapshot(target)
        result = self.run_unpack(strict, target)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn("path outside the install folder", result.stdout)
        self.assertEqual(installer.tree_snapshot(target), before)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    @unittest.skipIf(os.name == "nt", "executable permissions require a non Windows platform")
    def test_unpack_preserves_posix_modes(self):
        target = self.base / "unpack-modes-target"
        target.mkdir()
        (target / "install.py").write_bytes(b"Install fixture.\n")
        existing = {"claude/statusline-command.sh": 0o751, "templates/launchd-codex-launcher.sh": 0o700}
        for relative, mode in existing.items():
            path = target / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"Old executable fixture.\n")
            path.chmod(mode)
        modes = {
            "claude/statusline-command.sh": 0o100666,
            "templates/launchd-codex-launcher.sh": 0o100777,
            "new-executable.sh": 0o100100,
            "new-ordinary.txt": 0o100666,
        }
        addon = self.base / "unpack-modes.zip"
        manifest = "MANIFEST-addon-modes.txt"
        with zipfile.ZipFile(addon, "w") as archive:
            for relative, mode in modes.items():
                info = zipfile.ZipInfo(relative)
                info.external_attr = mode << 16
                archive.writestr(info, b"New mode fixture.\n")
            archive.writestr("ADDON.md", b"Addon fixture.\n")
            archive.writestr(manifest, "\n".join(sorted([*modes, "ADDON.md", manifest])) + "\n")
        previous_umask = os.umask(0o027)
        try:
            result = self.run_unpack(addon, target)
        finally:
            os.umask(previous_umask)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        expected = {**existing, "new-executable.sh": 0o751, "new-ordinary.txt": 0o640}
        for relative, mode in expected.items():
            self.assertEqual((target / relative).stat().st_mode & 0o777, mode)
            self.assertEqual((target / relative).read_bytes(), b"New mode fixture.\n")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_unpack_keeps_files_owned_by_addon_manifest(self):
        copied = self.copy_repo_without_local_machine_files("unpack-owned-repo")
        first = self.base / "unpack-owned-first.zip"
        result = self.run_bundle(copied, first)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        addon = self.base / "unpack-owned-addon.zip"
        result = self.run_addon(copied, addon)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        target = self.base / "unpack-owned-target"
        for bundle in (first, addon):
            with zipfile.ZipFile(bundle) as archive:
                archive.extractall(target)
        relative = "tools/daily_collect.py"
        content = (target / relative).read_bytes()
        (copied / relative).unlink()
        second = self.base / "unpack-owned-second.zip"
        result = self.run_bundle(copied, second)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        result = self.run_unpack(second, target)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual((target / relative).read_bytes(), content)
        self.assertIn(str(target / relative) + "  (kept (owned by MANIFEST-addon-daily.txt))", result.stdout)
        self.assertIn("0 removed, 0 backed up", result.stdout.splitlines()[-1])

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    @unittest.skipIf(os.name == "nt", "unsafe file names require a non Windows platform")
    def test_bundle_refuses_names_unpack_cannot_accept(self):
        for index, filename in enumerate(("unsafe:name.md", "unsafe-name.md.")):
            with self.subTest(filename=filename):
                copied = self.copy_repo_without_local_machine_files(f"unpack-invalid-{index}-repo")
                relative = "claude/skills/daily/" + filename
                (copied / relative).write_text("Unsafe name fixture.\n", encoding="utf-8")
                for kind, build in (("bundle", self.run_bundle), ("addon", self.run_addon)):
                    output = self.base / f"unpack-invalid-{index}-{kind}.zip"
                    result = build(copied, output)
                    self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                    self.assertIn(f"{relative}: name would be refused by --unpack", result.stdout)
                    self.assertFalse(output.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_unpack_refuses_clone_zip_slip_and_missing_manifest(self):
        target, first, second, previous, users, local_relative = self.unpack_fixture("unpack-refusal")
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        (target / ".git").mkdir()
        before = installer.tree_snapshot(target)
        result = self.run_unpack(second, target)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn("is a git clone; update it with git pull", result.stdout)
        self.assertEqual(installer.tree_snapshot(target), before)
        copied = self.copy_repo_without_local_machine_files("unpack-addon-clone-repo")
        addon = self.base / "unpack-addon-clone.zip"
        result = self.run_addon(copied, addon)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        result = self.run_unpack(addon, target)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertTrue((target / "MANIFEST-addon-daily.txt").is_file())
        self.assertTrue((target / ".git").is_dir())
        self.assertEqual((target / "MANIFEST.txt").read_text(encoding="utf-8").splitlines(), previous)
        self.assertTrue(result.stdout.rstrip().endswith("next: python install.py"))
        before = installer.tree_snapshot(target)
        for index, path in enumerate(("../escape.txt", "/escape.txt", "C:/escape.txt", r"nested\..\escape.txt", "unlisted.txt")):
            with self.subTest(path=path):
                unsafe = self.base / f"unpack-unsafe-{index}.zip"
                with zipfile.ZipFile(unsafe, "w") as archive:
                    archive.writestr("MANIFEST.txt", "MANIFEST.txt\n")
                    archive.writestr(path, "Unsafe fixture.\n")
                result = self.run_unpack(unsafe, target)
                self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                message = "not in the manifest" if path == "unlisted.txt" else "path outside the install folder"
                with zipfile.ZipFile(unsafe) as archive:
                    entry_name = archive.infolist()[-1].filename
                self.assertIn(f"{entry_name}: {message}", result.stdout)
                self.assertEqual(installer.tree_snapshot(target), before)
                self.assertFalse((target.parent / "escape.txt").exists())
        missing = self.base / "unpack-missing.zip"
        with zipfile.ZipFile(missing, "w") as archive:
            archive.writestr("fixture.txt", "Legacy fixture.\n")
        result = self.run_unpack(missing, target)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn("carries no manifest; it predates the unpack step", result.stdout)
        self.assertEqual(installer.tree_snapshot(target), before)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_unpack_without_previous_manifest_notes_and_removes_nothing(self):
        target, first, second, previous, users, local_relative = self.unpack_fixture("unpack-legacy")
        legacy = self.base / "unpack-legacy.zip"
        with zipfile.ZipFile(first) as source, zipfile.ZipFile(legacy, "w") as archive:
            for info in source.infolist():
                if info.filename != "MANIFEST.txt":
                    archive.writestr(info, source.read(info))
        legacy_target = self.base / "unpack-legacy-target-no-manifest"
        with zipfile.ZipFile(legacy) as archive:
            archive.extractall(legacy_target)
        result = self.run_unpack(second, legacy_target)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn(f"note: no previous manifest in {legacy_target}; files the previous release shipped and this one does not cannot be detected and stay in place", result.stdout)
        self.assertTrue((legacy_target / "claude/skills/unpack-probe/SKILL.md").is_file())
        self.assertIn("0 removed", result.stdout.splitlines()[-1])
        self.assertTrue((legacy_target / "MANIFEST.txt").is_file())

    def test_unpack_option_combinations_are_refused(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        for option in ("machine", "bundle", "addon", "out", "git-hooks"):
            with self.subTest(option=option):
                with self.assertRaisesRegex(ValueError, f"--unpack cannot be combined with --{option}"):
                    installer.parse_args(["--unpack", "x.zip", "--" + option, "m"])
        with self.assertRaisesRegex(ValueError, "missing value for --unpack"):
            installer.parse_args(["--unpack"])
        options = installer.parse_args(["--unpack", "x.zip", "--repo", str(self.base), "--dry-run"])
        self.assertEqual(options["repo"], self.base)
        self.assertTrue(options["dry_run"])

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_install_text_names_unpack(self):
        copied = self.copy_repo_without_local_machine_files("unpack-text-repo")
        bootstrap = "If the install folder's install.py does not know `--unpack` yet, extract install.py from the zip first (`unzip -o <zip> install.py` or Expand-Archive for that one file) and run that one."
        bundle = self.base / "unpack-text-bundle.zip"
        result = self.run_bundle(copied, bundle)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        with zipfile.ZipFile(bundle) as archive:
            self.assertIn("install.py --unpack", archive.read("INSTALL.md").decode("utf-8"))
            self.assertIn(bootstrap, archive.read("INSTALL.md").decode("utf-8"))
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["publish"] = True
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        published = self.base / "unpack-text-published.zip"
        result = self.run_bundle(copied, published)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        with zipfile.ZipFile(published) as archive:
            self.assertNotIn("install.py --unpack", archive.read("INSTALL.md").decode("utf-8"))
            self.assertNotIn(bootstrap, archive.read("INSTALL.md").decode("utf-8"))
        addon = self.base / "unpack-text-addon.zip"
        result = self.run_addon(copied, addon)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        with zipfile.ZipFile(addon) as archive:
            self.assertIn("install.py --unpack", archive.read("ADDON.md").decode("utf-8"))
            self.assertNotIn(bootstrap, archive.read("ADDON.md").decode("utf-8"))
            self.assertIn("If the install folder's install.py does not know `--unpack` yet, unzip this addon by hand this once; a harness bundle brings the newer install.py.", archive.read("ADDON.md").decode("utf-8"))

    def run_addon(self, copied, output, name="daily", extra=None):
        command = [
            sys.executable, str(REPO / "install.py"), "--addon", name,
            "--out", str(output), "--repo", str(copied), "--home", str(self.bundle_home(copied)),
        ]
        if extra:
            command.extend(extra)
        return subprocess.run(command, capture_output=True, text=True, check=False)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_addon_daily_zip(self):
        copied = self.copy_repo_without_local_machine_files("addon-zip-repo")
        addon = self.base / "addon.zip"
        result = self.run_addon(copied, addon)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn("addon gate:", result.stdout)
        self.assertIn("addon written", result.stdout)
        self.assertIn("(5 files)", result.stdout)
        with zipfile.ZipFile(addon) as archive:
            names = sorted(info.filename for info in archive.infolist() if not info.is_dir())
            instructions = archive.read("ADDON.md").decode("utf-8")
        self.assertEqual(names, ["ADDON.md", "MANIFEST-addon-daily.txt", "claude/skills/daily/SKILL.md", "tools/daily_collect.py", "tools/daily_collect_test.py"])
        self.assertTrue(instructions.startswith("# Daily addon\n\nBuilt "))
        self.assertIn("from an uncommitted tree.", instructions)
        fingerprint = hashlib.sha256(self.bundle_terms_file(copied).read_bytes()).hexdigest()[:8]
        self.assertRegex(instructions, r"Addon gate applied: \d+ global terms, 1 domain lists with 1 terms, fingerprints " + fingerprint)
        for step in ("1. Unzip this file", "2. Add a `daily` object", "3. Run `python install.py`", "4. Restart Claude Code and type `daily`."):
            self.assertIn(step, instructions)
        self.assertIn('"daily": {"output": "<folder for the summaries>"}', instructions)
        self.assertIn("~/.claude/local/machine.json", instructions)
        self.assertIn("Update: run `python install.py --unpack <zip>`", instructions)
        self.assertIn("Only the files listed above and this ADDON.md are written.", instructions)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_addon_usage_zip(self):
        copied = self.copy_repo_without_local_machine_files("addon-usage-repo")
        addon = self.base / "addon-usage.zip"
        result = self.run_addon(copied, addon, name="usage")
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn("addon gate:", result.stdout)
        self.assertIn("addon written", result.stdout)
        self.assertIn("(10 files)", result.stdout)
        with zipfile.ZipFile(addon) as archive:
            names = sorted(info.filename for info in archive.infolist() if not info.is_dir())
            instructions = archive.read("ADDON.md").decode("utf-8")
        self.assertEqual(names, sorted([
            "ADDON.md",
            "MANIFEST-addon-usage.txt",
            "monitor/local.py",
            "monitor/local.html",
            "monitor/heartbeat.py",
            "monitor/local_test.py",
            "monitor/heartbeat_test.py",
            "monitor/fixtures/proxy-credentials.json",
            "monitor/USAGE.md",
            "claude/skills/usage/SKILL.md",
        ]))
        self.assertTrue(instructions.startswith("# Usage addon\n\nBuilt "))
        for step in ("1. Unzip this file", "2. Run `python install.py`", "3. Restart Claude Code and type `usage`."):
            self.assertIn(step, instructions)
        self.assertIn("http://127.0.0.1:9000", instructions)
        self.assertIn("No key in `machine.local.json` is needed.", instructions)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_addon_dry_run_writes_nothing(self):
        copied = self.copy_repo_without_local_machine_files("addon-dry-repo")
        addon = self.base / "addon-dry-parent" / "addon.zip"
        result = self.run_addon(copied, addon, extra=["--dry-run"])
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn("addon would write {} (5 files)".format(addon), result.stdout)
        self.assertFalse(addon.parent.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_addon_unknown_is_refused(self):
        copied = self.copy_repo_without_local_machine_files("addon-unknown-repo")
        addon = self.base / "addon-unknown.zip"
        result = self.run_addon(copied, addon, name="missing")
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertEqual(result.stdout, "addon refused: unknown addon missing; available addons: daily, usage\n")
        self.assertFalse(addon.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_addon_output_exists_is_refused(self):
        copied = self.copy_repo_without_local_machine_files("addon-existing-repo")
        for directory in (False, True):
            with self.subTest(directory=directory):
                addon = self.base / ("addon-existing-directory" if directory else "addon-existing.zip")
                if directory:
                    addon.mkdir()
                else:
                    addon.write_bytes(b"keep")
                result = self.run_addon(copied, addon)
                self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                self.assertIn("addon refused: addon output must not exist: {}".format(addon), result.stdout)
                self.assertEqual(list(addon.iterdir()) if directory else addon.read_bytes(), [] if directory else b"keep")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_addon_cannot_combine_with_bundle_or_machine(self):
        copied = self.copy_repo_without_local_machine_files("addon-combined-repo")
        addon = self.base / "addon-combined.zip"
        for option, value in (("--bundle", TEST_MACHINE), ("--machine", TEST_MACHINE), ("--git-hooks", str(copied))):
            with self.subTest(option=option):
                result = self.run_addon(copied, addon, extra=[option, value])
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("--addon cannot be combined with " + option, result.stderr)
                self.assertIn("usage: python install.py", result.stderr)
                self.assertFalse(addon.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_addon_gate_refuses_terms(self):
        copied = self.copy_repo_without_local_machine_files("addon-gate-repo")
        term = "addonprobe" + " exclusion"
        self.bundle_terms_file(copied).write_text(term + "\n", encoding="utf-8")
        skill = copied / "claude/skills/daily/SKILL.md"
        original = skill.read_text(encoding="utf-8")
        line_number = len((original + "\n").splitlines()) + 1
        skill.write_text(original + "\n" + term + "\n", encoding="utf-8")
        addon = self.base / "addon-gate.zip"
        result = self.run_addon(copied, addon)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn("GATE claude/skills/daily/SKILL.md:{}: {}".format(line_number, term), result.stdout)
        self.assertIn("addon refused: 1 hits", result.stdout)
        self.assertFalse(addon.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_addon_installs_over_a_bundle_tree(self):
        copied = self.copy_repo_without_local_machine_files("addon-source-repo")
        addon = self.base / "addon-install.zip"
        result = self.run_addon(copied, addon)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        (copied / "machines" / (TEST_MACHINE + ".local.json")).write_text(json.dumps({"plan_tools": False}), encoding="utf-8")
        target = self.base / "addon-target-bundle"
        result = self.run_bundle(copied, target)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        for relative in ("claude/skills/daily", "tools/daily_collect.py", "tools/daily_collect_test.py"):
            self.assertFalse((target / relative).exists(), relative)
        with zipfile.ZipFile(addon) as archive:
            archive.extractall(target)
        home = self.new_home("addon-install-home")
        with mock.patch.dict(globals(), REPO=target):
            installed = self.run_install(home, target)
        self.assertEqual(installed.returncode, 0, installed.stderr or installed.stdout)
        destination = home / ".claude/skills/daily/SKILL.md"
        self.assertTrue(destination.is_file())
        self.assertEqual(destination.read_bytes(), (copied / "claude/skills/daily/SKILL.md").read_bytes())
        tested = subprocess.run(
            [sys.executable, str(target / "tools/daily_collect_test.py")], cwd=target,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=scaled(120), check=False,
        )
        self.assertEqual(tested.returncode, 0, tested.stderr or tested.stdout)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_addon_requires_every_declared_domain_list(self):
        copied = self.copy_repo_without_local_machine_files("addon-required-domain-repo")
        self.declare_bundle_domains(copied, ["probe", "missing"])
        addon = self.base / "addon-required-domain.zip"
        result = self.run_addon(copied, addon)
        bundle = self.run_bundle(copied, self.base / "addon-required-domain-bundle")
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertEqual(bundle.returncode, 2, bundle.stderr or bundle.stdout)
        self.assertEqual(result.stdout, bundle.stdout.replace("bundle refused:", "addon refused:"))
        self.assertIn("domain missing is owned by domain-owner but ", result.stdout)
        self.assertIn("does not exist", result.stdout)
        self.assertFalse(addon.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_addon_missing_paths_are_refused(self):
        for index, relative in enumerate(("tools/daily_collect.py", "claude/skills/daily/")):
            with self.subTest(relative=relative):
                copied = self.copy_repo_without_local_machine_files("addon-missing-path-{}-repo".format(index))
                source = copied / relative
                self.assertTrue(source.resolve().is_relative_to(self.base.resolve()))
                if source.is_dir():
                    shutil.rmtree(source)
                else:
                    source.unlink()
                addon = self.base / "addon-missing-path-{}.zip".format(index)
                result = self.run_addon(copied, addon)
                self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                self.assertIn("addon refused: {} is missing".format(relative), result.stdout)
                self.assertFalse(addon.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_addon_empty_tree_is_refused(self):
        copied = self.copy_repo_without_local_machine_files("addon-empty-tree-repo")
        source = copied / "claude/skills/daily"
        self.assertTrue(source.resolve().is_relative_to(self.base.resolve()))
        shutil.rmtree(source)
        source.mkdir()
        addon = self.base / "addon-empty-tree.zip"
        for cached in (False, True):
            with self.subTest(cached=cached):
                if cached:
                    (source / "ignored.pyc").write_bytes(b"cached")
                result = self.run_addon(copied, addon)
                self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                self.assertIn("addon refused: claude/skills/daily/ holds no files", result.stdout)
                self.assertFalse(addon.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_addon_and_bundle_accept_uppercase_zip_suffix(self):
        copied = self.copy_repo_without_local_machine_files("addon-uppercase-repo")
        for name, build in (("addon", self.run_addon), ("bundle", self.run_bundle)):
            with self.subTest(name=name):
                output = self.base / (name + ".release.ZIP")
                result = build(copied, output)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                self.assertTrue(zipfile.is_zipfile(output))
                self.assertIn(output.name, [path.name for path in output.parent.iterdir()])

    def test_addon_install_text_uses_named_steps(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        addon = {"description": "Fixture addon.", "paths": ("fixture.txt",), "steps": ("1. TODO: configure the fixture addon.",)}
        with mock.patch.dict(installer.ADDONS, sample=addon):
            text = installer.addon_install_text("sample", "2026-09-22", "fixture", "Fixture gate record")
        self.assertIn("# Sample addon", text)
        self.assertIn(addon["steps"][0], text)
        self.assertNotIn("daily", text)

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_addon_requires_domain_lists(self):
        copied = self.copy_repo_without_local_machine_files("addon-no-domains-repo", terms=False)
        addon = self.base / "addon-no-domains.zip"
        result = self.run_addon(copied, addon)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn("addon refused: no domain lists under ", result.stdout)
        self.assertIn("(one file per engagement or product family, see README)", result.stdout)
        self.assertFalse(addon.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_addon_directory_skips_cached_files_and_refuses_terms(self):
        copied = self.copy_repo_without_local_machine_files("addon-tree-repo")
        skill = copied / "claude/skills/daily"
        cache = skill / "__pycache__"
        cache.mkdir()
        (cache / "bundle-terms.txt").write_text("ignored", encoding="utf-8")
        (skill / "ignored.pyc").write_bytes(b"\xff")
        addon = self.base / "addon-tree"
        result = self.run_addon(copied, addon)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(len([path for path in addon.rglob("*") if path.is_file()]), 5)
        (skill / "bundle-terms.txt").write_text("refuse", encoding="utf-8")
        refused = self.base / "addon-tree-refused"
        result = self.run_addon(copied, refused)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn("terms file inside the bundle tree: claude/skills/daily/bundle-terms.txt", result.stdout)
        self.assertFalse(refused.exists())

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_addon_applies_all_domains_and_deduplicates_terms(self):
        copied = self.copy_repo_without_local_machine_files("addon-domains-repo")
        term = "addonprobe" + " exclusion"
        terms = self.bundle_terms_file(copied)
        terms.write_text(term + "\n" + term + "\n", encoding="utf-8")
        second = terms.with_name("second.txt")
        second.write_text(term + "\n", encoding="utf-8")
        machine_path = copied / "machines" / (TEST_MACHINE + ".json")
        machine = read_json_test(machine_path)
        machine["owns"] = ["probe", "second"]
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        addon = self.base / "addon-domains.zip"
        result = self.run_addon(copied, addon)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertRegex(result.stdout, r"addon gate: \d+ global terms, 1 terms from 2 domain lists")
        fingerprints = ", ".join(sorted(hashlib.sha256(path.read_bytes()).hexdigest()[:8] for path in (terms, second)))
        with zipfile.ZipFile(addon) as archive:
            self.assertIn("fingerprints " + fingerprints, archive.read("ADDON.md").decode("utf-8"))

    def assert_gate_matches_reference(self, source, content, expected_hits):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        terms = installer.parse_bundle_terms(source, "fixture")
        entries = [("fixture.txt", content)]
        hits = 0
        with contextlib.redirect_stdout(io.StringIO()) as reference:
            for relative, data in entries:
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    print(f"GATE {relative}: binary or non-UTF-8 content")
                    hits += 1
                    continue
                for number, line in enumerate(text.splitlines(), 1):
                    for term, pattern in terms:
                        if pattern.search(line):
                            print(f"GATE {relative}:{number}: {term}")
                            hits += 1
        with contextlib.redirect_stdout(io.StringIO()) as output:
            actual = installer.bundle_gate(entries, terms)
        self.assertEqual(hits, expected_hits)
        self.assertEqual((actual, output.getvalue()), (hits, reference.getvalue()))

    def test_gate_prefilter_whole_word(self):
        self.assert_gate_matches_reference("probe", b"probes probe unprobed", 1)

    def test_gate_prefilter_multiword_tab_and_split_lines(self):
        self.assert_gate_matches_reference("alpha beta", b"alpha\tbeta\nalpha\nbeta", 1)

    def test_gate_prefilter_uppercase(self):
        self.assert_gate_matches_reference("probe", b"PROBE", 1)

    def test_gate_prefilter_dotted_i(self):
        self.assert_gate_matches_reference("intel", "\u0130ntel".encode("utf-8"), 1)

    def test_gate_prefilter_dotless_i(self):
        self.assert_gate_matches_reference("intel", "\u0131ntel".encode("utf-8"), 1)

    def test_gate_prefilter_kelvin_sign(self):
        self.assert_gate_matches_reference("kelvin", "\u212aelvin".encode("utf-8"), 1)

    def test_gate_prefilter_long_s(self):
        self.assert_gate_matches_reference("sale", "\u017fale".encode("utf-8"), 1)

    def test_gate_prefilter_non_ascii_term(self):
        self.assert_gate_matches_reference("\u00e9\u00e9", "\u00c9\u00c9".encode("utf-8"), 1)

    def test_gate_prefilter_non_utf8(self):
        self.assert_gate_matches_reference("probe", b"\xff", 1)

    def test_gate_prefilter_no_hits(self):
        self.assert_gate_matches_reference("probe\nalpha beta", b"unrelated content", 0)

    def test_gate_prefilter_preserves_line_and_term_order(self):
        self.assert_gate_matches_reference("probe\nsubstr:x-y\nalpha beta", b"alpha beta probe prefix-x-y-suffix\nprobe x-y", 5)

    def test_gate_fragment_uses_longest_ascii_run(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        self.assertEqual(installer.gate_fragment("alpha beta-gamma"), "beta-gamma")
        self.assertIsNone(installer.gate_fragment("\u00e9\u00e9"))
        self.assertEqual(installer.gate_fragment("\u00e9ABC\u00e9de"), "abc")

    def test_committed_machine_texts_parses_sizes_and_missing(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        content = b"\xef\xbb\xbf{\nheader blob 123\n\xff}\n"
        batch = b"abc blob " + str(len(content)).encode("ascii") + b"\n" + content + b"\nHEAD:machines/absent.json missing\n"
        result = subprocess.CompletedProcess([], 0, stdout=batch, stderr=b"")
        with mock.patch.object(installer.subprocess, "run", return_value=result) as run:
            texts = installer.committed_machine_texts(REPO, ["probe", "absent"])
        self.assertEqual(texts, {"probe": "{\nheader blob 123\n\ufffd}\n", "absent": None})
        run.assert_called_once_with(
            ["git", "-C", str(REPO), "cat-file", "--batch"],
            input=b"HEAD:machines/probe.json\nHEAD:machines/absent.json\n",
            capture_output=True, check=False,
        )

    def test_committed_machine_texts_reports_process_failures(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        for failure in (OSError("unavailable"), subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"unavailable")):
            with self.subTest(failure=failure), mock.patch.object(installer.subprocess, "run", side_effect=[failure]):
                with self.assertRaisesRegex(installer.BundleRefusal, "cannot read committed machines/probe.json: unavailable"):
                    installer.committed_machine_texts(REPO, ["probe"])

    def test_machine_owns_refuses_missing_text(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        with mock.patch.object(Path, "exists", return_value=True):
            self.assertRaisesRegex(installer.BundleRefusal, "cannot read committed machines/probe.json", installer.machine_owns, REPO, "probe", texts={})

    def test_committed_machine_process_failure_names_every_request(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        for failure in (OSError("unavailable"), subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"unavailable")):
            with self.subTest(failure=failure), mock.patch.object(installer.subprocess, "run", side_effect=[failure]):
                with self.assertRaises(installer.BundleRefusal) as raised:
                    installer.committed_machine_texts(REPO, ["probe", "second"])
            self.assertEqual(str(raised.exception), f"{REPO}: cannot read committed machines/probe.json, machines/second.json: unavailable")

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle creation requires repository terms")
    def test_bundle_dry_run_reads_ownership_in_one_batch(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        copied = self.copy_repo_without_local_machine_files("bundle-batch-repo")
        self.initialize_bundle_git(copied)
        options = {"bundle": TEST_MACHINE, "repo": copied, "home": self.bundle_home(copied), "out": self.base / "batch.zip", "dry_run": True}
        with mock.patch.object(installer.subprocess, "run", wraps=installer.subprocess.run) as run, contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(installer.build_bundle(options), 0)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(sum("cat-file" in command for command in commands), 1)
        self.assertEqual(sum("show" in command for command in commands), 0)
        global_count = len(installer.dedupe_terms(installer.bundle_forbidden_terms()))
        self.assertIn(f"bundle gate: {global_count} global terms, 1 terms from 1 domain lists, owned: none\n", output.getvalue())
        self.assertIn("bundle would write ", output.getvalue())
        self.assertFalse(options["out"].exists())

    def test_custom_home_skips_absolute_machine_path(self):
        home = self.new_home("absolute-path-home")
        copied = self.copy_repo_without_local_machine_files("absolute-path-repo")
        outside = self.base / "absolute-path-target.json"
        original = b'{"permissions":{"allow":["Danger(rule)"]}}\n'
        outside.write_bytes(original)
        override = {
            "remove_allow_rules": [
                {"file": str(outside.resolve()), "match": "Danger"}
            ]
        }
        (copied / "machines" / f"{TEST_MACHINE}.local.json").write_text(
            json.dumps(override), encoding="utf-8"
        )
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(outside.read_bytes(), original)
        self.assertIn("skipped (absolute path under a custom home)", result.stdout)

    def test_manifest_deletions_are_machine_scoped(self):
        copied = self.copy_repo_without_local_machine_files("machine-delete-schema-repo")
        self.assertEqual(read_json_test(copied / "install-manifest.json")["delete"], [])
        for path in (copied / "machines").glob("*.json"):
            with self.subTest(machine=path.stem):
                machine = read_json_test(path)
                if "delete" in machine:
                    self.assertIsInstance(machine["delete"], list)
                    self.assertTrue(all(isinstance(item, str) and item.startswith(".claude/") for item in machine["delete"]))

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "historical deletions require the source repository")
    def test_tracked_machine_retains_historical_skill_deletion(self):
        result = subprocess.run(["git", "ls-files", "machines/*.json"], cwd=REPO, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        profiles = [read_json_test(REPO / relative) for relative in result.stdout.splitlines()]
        self.assertTrue(any(".claude/skills/unslop" in profile.get("delete", []) for profile in profiles))

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "historical deletions require the source repository")
    def test_tracked_machines_retire_ship_skill(self):
        result = subprocess.run(["git", "ls-files", "machines/*.json"], cwd=REPO, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        profiles = result.stdout.splitlines()
        self.assertTrue(profiles)
        for relative in profiles:
            with self.subTest(profile=relative):
                profile = read_json_test(REPO / relative)
                self.assertIn(".claude/skills/ship", profile.get("delete", []))

    def test_empty_merged_delete_list_preserves_own_skills(self):
        home = self.new_home("empty-delete-home")
        copied = self.copy_repo_without_local_machine_files("empty-delete-repo")
        local_path = home / ".claude" / "local" / "machine.local.json"
        local_path.parent.mkdir(parents=True)
        local_path.write_text(json.dumps({"delete": []}), encoding="utf-8")
        planted = []
        for name in ("own-skill", "unslop", "checkpoint", "audit"):
            path = home / ".claude" / "skills" / name / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"personal skill\n")
            planted.append(path)
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        for path in planted:
            self.assertEqual(path.read_bytes(), b"personal skill\n")

    def test_machine_delete_paths_are_removed(self):
        home = self.new_home("machine-delete-home")
        copied = self.copy_repo_without_local_machine_files("machine-delete-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["delete"] = [".claude/agents/planted.md"]
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        planted = home / ".claude" / "agents" / "planted.md"
        planted.parent.mkdir(parents=True)
        planted.write_text("remove me\n", encoding="utf-8")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(planted.exists())

    def test_install_retires_ship_skill_and_installs_takeoff(self):
        home = self.new_home("ship-retirement-home")
        copied = self.copy_repo_without_local_machine_files("ship-retirement-repo")
        machine_path = copied / "machines" / f"{TEST_MACHINE}.json"
        machine = read_json_test(machine_path)
        machine["delete"] = [".claude/skills/ship"]
        machine_path.write_text(json.dumps(machine), encoding="utf-8")
        skills = home / ".claude" / "skills"
        retired = skills / "ship"
        retired.mkdir(parents=True)
        (retired / "SKILL.md").write_bytes(b"old skill\n")
        result = self.run_install(home, copied)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertFalse(retired.exists())
        self.assertTrue((skills / "takeoff" / "SKILL.md").is_file())

    def test_read_only_skill_file_is_replaced(self):
        home = self.new_home("read-only-skill-home")
        copied = self.copy_repo_without_local_machine_files("read-only-skill-repo")
        skill = home / ".claude" / "skills" / "takeoff"
        stale = skill / ".git" / "objects" / "pack" / "stale.idx"
        stale.parent.mkdir(parents=True)
        stale.write_text("stale\n", encoding="utf-8")
        os.chmod(stale, 0o444)

        result = self.run_install(home, copied)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(stale.exists())
        self.assertTrue((skill / "SKILL.md").is_file())


class ProxyInstallerTests(unittest.TestCase):
    new_home = InstallerTests.new_home
    copy_repo_without_local_machine_files = InstallerTests.copy_repo_without_local_machine_files
    bundle_home = InstallerTests.bundle_home
    bundle_terms_file = InstallerTests.bundle_terms_file
    declare_bundle_domains = InstallerTests.declare_bundle_domains
    run_bundle = InstallerTests.run_bundle

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix=TEST_TEMP_PREFIX)
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.home = self.new_home("home with spaces")
        self.repo = self.new_home("repo")
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.key = "sk-" + "cpa-TESTKEY"
        (self.home / "client.key").write_text(self.key + "\n", encoding="utf-8")
        self.machine = {
            "name": "probe", "os": "linux", "codex_model": "gpt-6-astra", "statusline": False, "design": False,
            "proxy": {"host": "127.0.0.1", "key_file": "client.key"},
        }
        for relative, content in {
            "machines/probe.md": "# Probe\n", "claude/CLAUDE.md": "# Shared\n",
            "codex/AGENTS.md": "# Shared\n", "install-manifest.json": "{}",
        }.items():
            path = self.repo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    def run_proxy_install(self, dry_run=False):
        (self.repo / "machines/probe.json").write_text(json.dumps(self.machine), encoding="utf-8")
        flag = "-" * 2
        args = [flag + "machine", "probe", flag + "home", str(self.home), flag + "repo", str(self.repo), flag + "no-tests"]
        if dry_run:
            args.append(flag + "dry-run")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = self.module.main(args)
        return result, output.getvalue()

    def written_paths(self):
        directory = self.module.proxy_path(self.module.proxy_bin_dir(self.machine), self.home)
        profiles = [self.home / ".claude-proxy/settings.json", self.home / ".codex-proxy/config.toml", self.home / ".codex-proxy/auth.json"]
        launchers = [directory / name for name in ("claude", "codex", "claude-proxy", "codex-proxy")]
        if self.machine["os"] == "windows":
            launchers += [path.with_suffix(".cmd") for path in launchers]
        return profiles, launchers

    def _probe_environment(self, curl_name, curl_body):
        probe_dir = self.home / "probe bin"
        probe_dir.mkdir()
        probe = probe_dir / curl_name
        probe.write_text(curl_body, encoding="utf-8", newline="\r\n" if curl_name.endswith(".cmd") else "\n")
        if not curl_name.endswith(".cmd"):
            probe.chmod(0o755)
        environment = os.environ.copy()
        environment["PATH"] = str(probe_dir) + os.pathsep + environment.get("PATH", "")
        environment["HARNESS_PROXY"] = ""
        for name in ("CODEX_HOME", "OPENAI_BASE_URL", "ANTHROPIC_BASE_URL"):
            environment.pop(name, None)
        return environment

    def test_no_proxy_does_nothing(self):
        del self.machine["proxy"]
        result, output = self.run_proxy_install()
        self.assertEqual(result, 0, output)
        self.assertNotIn("proxy", output)
        self.assertFalse((self.home / ".claude-proxy").exists())
        self.assertFalse((self.home / ".codex-proxy").exists())
        self.assertFalse((self.home / ".claude/local/bin").exists())

    def test_proxy_profile_uses_configured_effort(self):
        import tomllib
        for effort in ("minimal", "low", "medium", "high", "xhigh"):
            with self.subTest(effort=effort):
                self.machine["codex_effort"] = effort
                result, output = self.run_proxy_install()
                self.assertEqual(result, 0, output)
                config = tomllib.loads((self.home / ".codex-proxy/config.toml").read_text(encoding="utf-8"))
                self.assertEqual(config["model_reasoning_effort"], effort)

    def test_proxy_effort_default_without_install(self):
        import tomllib
        installer = self.module.Installer(self.home, self.repo, False)
        with contextlib.redirect_stdout(io.StringIO()):
            self.module.install_proxy(installer, self.machine, False, self.key)
        config = tomllib.loads((self.home / ".codex-proxy/config.toml").read_text(encoding="utf-8"))
        self.assertEqual(config["model_reasoning_effort"], "high")

    def test_proxy_null_effort_preserves_existing_value(self):
        import tomllib
        self.machine["codex_effort"] = None
        result, output = self.run_proxy_install()
        self.assertEqual(result, 0, output)
        path = self.home / ".codex-proxy/config.toml"
        self.assertNotIn("model_reasoning_effort", tomllib.loads(path.read_text(encoding="utf-8")))
        path.write_bytes(b'model_reasoning_effort = "high"\n' + path.read_bytes())
        result, output = self.run_proxy_install()
        self.assertEqual(result, 0, output)
        self.assertEqual(tomllib.loads(path.read_text(encoding="utf-8"))["model_reasoning_effort"], "high")

    def test_linux_profiles_and_launchers(self):
        import tomllib
        result, output = self.run_proxy_install()
        self.assertEqual(result, 0, output)
        profiles, launchers = self.written_paths()
        self.assertEqual(len(profiles + launchers), 7)
        settings = read_json_test(profiles[0])
        self.assertEqual(settings["env"], {
            "ANTHROPIC_BASE_URL": "http://127.0.0.1:8317", "ANTHROPIC_AUTH_TOKEN": self.key,
            "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1",
        })
        self.assertNotIn("statusLine", settings)
        config = tomllib.loads(profiles[1].read_text(encoding="utf-8"))
        self.assertEqual(config["model"], "gpt-6-astra")
        self.assertEqual(config["model_reasoning_effort"], "high")
        provider = config["model_providers"]["cliproxyapi"]
        self.assertEqual(provider["experimental_bearer_token"], self.key)
        self.assertFalse(provider["requires_openai_auth"])
        self.assertEqual(provider["base_url"], "http://127.0.0.1:8317/v1")
        self.assertEqual(provider["model_catalog_url"], "http://127.0.0.1:8317/v1/models")
        self.assertNotIn("projects", config)
        self.assertEqual(read_json_test(profiles[2]), {"OPENAI_API_KEY": self.key})
        self.assertTrue(profiles[2].read_bytes().endswith(b"\n"))
        for path in launchers:
            content = path.read_bytes()
            self.assertNotIn(self.key.encode(), content)
            self.assertNotIn(b"\r", content)
            self.assertIn(b"Written by install.py", content)
            self.assertIn(b"HARNESS_PROXY=off", content)
        if os.name != "nt":
            for path in profiles + launchers:
                self.assertEqual(path.stat().st_mode & 0o777, 0o600 if path in profiles else 0o755)
        self.assertEqual(sum(str(path) in output for path in profiles + launchers), 7)

    def test_windows_launchers_and_line_endings(self):
        self.machine["os"] = "windows"
        result, output = self.run_proxy_install()
        self.assertEqual(result, 0, output)
        profiles, launchers = self.written_paths()
        self.assertEqual(len(profiles + launchers), 11)
        for path in profiles + launchers:
            content = path.read_bytes()
            if path in launchers:
                self.assertNotIn(self.key.encode(), content)
                if path.suffix == ".cmd":
                    self.assertIn(b"\r\n", content)
                    self.assertNotIn(b"\n", content.replace(b"\r\n", b""))
                else:
                    self.assertNotIn(b"\r", content)
        codex = (self.home / ".claude/local/bin/codex.cmd").read_text()
        self.assertLess(codex.index("where $PATH:codex.cmd"), codex.index("where $PATH:codex 2"))
        self.assertIn("setlocal DisableDelayedExpansion", codex)
        self.assertIn("exit /b %errorlevel%", codex)
        self.assertIn("proxy launchers in", output)

    def test_darwin_defaults(self):
        self.machine["os"] = "darwin"
        del self.machine["codex_model"]
        native = self.home / ".local/bin/claude"
        native.parent.mkdir(parents=True)
        native.write_bytes(b"native binary placeholder")
        self.assertEqual(self.run_proxy_install()[0], 0)
        self.assertTrue((self.home / ".claude/local/bin/claude").is_file())
        self.assertEqual(native.read_bytes(), b"native binary placeholder")
        self.assertIn('model = "gpt-6.3-astra"', (self.home / ".codex-proxy/config.toml").read_text())

    def test_preserve_settings_and_replace_environment(self):
        path = self.home / ".claude-proxy/settings.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"foreign": [1], "env": {"KEEP": "yes", "ANTHROPIC_AUTH_TOKEN": "old"}, "statusLine": None}))
        self.machine["statusline"] = True
        (self.repo / "claude/statusline-command.sh").write_text("#!/bin/sh\n")
        self.assertEqual(self.run_proxy_install()[0], 0)
        settings = read_json_test(path)
        self.assertEqual(settings["foreign"], [1])
        self.assertEqual(settings["env"]["KEEP"], "yes")
        self.assertEqual(settings["env"]["ANTHROPIC_AUTH_TOKEN"], self.key)
        self.assertIsNone(settings["statusLine"])
        self.assertTrue(list((self.home / ".claude/local").glob("backup-*")))

    def test_invalid_settings_are_replaced(self):
        path = self.home / ".claude-proxy/settings.json"
        path.parent.mkdir()
        for content in ("broken", "[]", '{"env": null}'):
            with self.subTest(content=content):
                path.write_text(content)
                self.assertEqual(self.run_proxy_install()[0], 0)
                self.assertEqual(read_json_test(path)["env"]["ANTHROPIC_AUTH_TOKEN"], self.key)

    def test_statusline_matches_normal_settings(self):
        self.machine["statusline"] = True
        (self.repo / "claude/statusline-command.sh").write_text("#!/bin/sh\n")
        self.assertEqual(self.run_proxy_install()[0], 0)
        self.assertEqual(read_json_test(self.home / ".claude-proxy/settings.json")["statusLine"], read_json_test(self.home / ".claude/settings.json")["statusLine"])

    def test_preserves_existing_projects_tail_unchanged(self):
        path = self.home / ".codex-proxy/config.toml"
        path.parent.mkdir()
        tail = b'[projects."/old"] # Keep this entry\r\ntrust_level = "trusted"\r\n\r\n[other]\r\nvalue = 1\r\n\r\n'
        path.write_bytes(b'model = "old"\n' + tail)
        self.machine["codex_model"] = "test-model"
        self.assertEqual(self.run_proxy_install()[0], 0)
        first = path.read_bytes()
        self.assertEqual(self.run_proxy_install()[0], 0)
        self.assertEqual(path.read_bytes(), first)
        content = first.decode()
        self.assertTrue(first.endswith(tail))
        self.assertIn('model = "test-model"', content)
        self.assertEqual(content.count('[projects."'), 1)

    def test_key_rotation_updates_auth(self):
        self.assertEqual(self.run_proxy_install()[0], 0)
        (self.home / "client.key").write_text("replacement-placeholder\n")
        self.assertEqual(self.run_proxy_install()[0], 0)
        for path in self.written_paths()[0]:
            self.assertIn("replacement-placeholder", path.read_text())
            self.assertNotIn(self.key, path.read_text())

    def test_missing_key_refuses_before_writes(self):
        self.machine["proxy"]["key_file"] = "missing.key"
        result, output = self.run_proxy_install()
        self.assertEqual(result, 2)
        self.assertIn(f"install refused: proxy key file not found: {self.home / 'missing.key'} (copy the device's client key there by hand first)", output)
        self.assertFalse((self.home / ".claude").exists())

    def test_missing_key_dry_run_lists_every_path(self):
        self.machine["proxy"]["key_file"] = "missing.key"
        result, output = self.run_proxy_install(dry_run=True)
        self.assertEqual(result, 0, output)
        self.assertEqual(output.count(f"would write (key file missing: {self.home / 'missing.key'})"), 7)
        for path in sum(self.written_paths(), []):
            self.assertIn(str(path), output)
            self.assertFalse(path.exists())

    def test_dry_run_with_key_writes_nothing(self):
        result, output = self.run_proxy_install(dry_run=True)
        self.assertEqual(result, 0, output)
        for path in sum(self.written_paths(), []):
            self.assertIn(str(path), output)
            self.assertFalse(path.exists())

    def test_proxy_validation_types_and_required_keys(self):
        valid = self.machine["proxy"].copy()
        cases = [(None, "proxy must be an object"), ([], "proxy must be an object")]
        for key in ("host", "key_file", "claude_command", "codex_command", "bin_dir"):
            for value in (None, 1, [], "", " "):
                cases.append(({**valid, key: value}, f"proxy.{key} must be a non empty string"))
        for key in ("host", "key_file"):
            cases.append(({field: value for field, value in valid.items() if field != key}, f"proxy.{key} must be a non empty string"))
        for proxy, message in cases:
            with self.subTest(proxy=proxy):
                self.machine["proxy"] = proxy
                result, output = self.run_proxy_install()
                self.assertEqual(result, 2, output)
                self.assertIn("install refused:", output)
                self.assertIn(message, output)

    def test_proxy_validation_port_scheme_unknown_os(self):
        valid = self.machine["proxy"].copy()
        for key, values, message in (
            ("port", (0, 65536, True, 1.5, "8317", None), "port must be an integer from 1 to 65535"),
            ("scheme", ("ftp", "", 1, [], None), "scheme must be http or https"),
        ):
            for value in values:
                with self.subTest(key=key, value=value):
                    self.machine["proxy"] = {**valid, key: value}
                    result, output = self.run_proxy_install()
                    self.assertEqual(result, 2, output)
                    self.assertIn(message, output)
        self.machine["proxy"] = {**valid, "z": 1, "a": 2}
        self.assertIn("unknown keys: a, z", self.run_proxy_install()[1])
        self.machine["proxy"] = valid
        self.machine["os"] = "other-os"
        self.assertIn("got 'other-os'", self.run_proxy_install()[1])

    def test_trusted_is_an_unknown_key(self):
        self.machine["proxy"]["trusted"] = ["/tmp/work"]
        result, output = self.run_proxy_install()
        self.assertEqual(result, 2, output)
        self.assertIn("proxy has unknown keys: trusted", output)
        self.assertFalse((self.home / ".claude").exists())

    def test_foreign_launcher_refuses_whole_install(self):
        self.machine["os"] = "windows"
        path = self.home / ".claude/local/bin/codex-proxy.cmd"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"foreign binary placeholder")
        before = self.module.tree_snapshot(self.home)
        result, output = self.run_proxy_install()
        self.assertEqual(result, 2, output)
        self.assertIn(f"install refused: {path} exists and was not written by install.py (set proxy.bin_dir to another folder or move that file)", output)
        self.assertEqual(self.module.tree_snapshot(self.home), before)
        self.assertNotIn("ACTION", output)

    def test_foreign_launcher_dry_run_reports_and_continues(self):
        path = self.home / ".claude/local/bin/claude"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"foreign binary placeholder")
        before = self.module.tree_snapshot(self.home)
        for key_file in ("client.key", "missing.key"):
            with self.subTest(key_file=key_file):
                self.machine["proxy"]["key_file"] = key_file
                result, output = self.run_proxy_install(dry_run=True)
                self.assertEqual(result, 0, output)
                self.assertIn(f"ACTION  {path}  (would refuse (existing file not written by install.py))", output)
                self.assertEqual(output.count("would refuse"), 1)
                self.assertIn("install complete", output)
                for destination in sum(self.written_paths(), []):
                    self.assertIn(str(destination), output)
                self.assertEqual(self.module.tree_snapshot(self.home), before)

    def check_symlink_collision(self, dangling):
        self.machine["proxy"]["bin_dir"] = ".local/bin"
        path = self.home / ".local/bin/claude"
        path.parent.mkdir(parents=True)
        target = self.home / "native-claude"
        if not dangling:
            target.write_bytes(b"native binary placeholder")
        try:
            path.symlink_to(target)
        except OSError as exc:
            self.skipTest(f"symlink creation unavailable: {exc}")
        for dry_run in (False, True):
            result, output = self.run_proxy_install(dry_run=dry_run)
            self.assertEqual(result, 0 if dry_run else 2, output)
            self.assertIn("would refuse" if dry_run else "install refused:", output)
            self.assertIn(str(path), output)
            self.assertTrue(path.is_symlink())
            self.assertEqual(Path(os.readlink(path)), target)
            self.assertFalse((self.home / ".claude/local/machine-name").exists())
            if dangling:
                self.assertFalse(target.exists())
            else:
                self.assertEqual(target.read_bytes(), b"native binary placeholder")

    def test_native_symlink_is_not_overwritten(self):
        self.check_symlink_collision(dangling=False)

    def test_dangling_symlink_is_not_overwritten(self):
        self.check_symlink_collision(dangling=True)

    def test_managed_launcher_can_be_updated(self):
        path = self.home / ".claude/local/bin/claude"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"# Written by install.py from the machine's proxy block\nold launcher\n")
        result, output = self.run_proxy_install()
        self.assertEqual(result, 0, output)
        self.assertIn(b"claude via the proxy pool", path.read_bytes())
        self.assertNotIn(b"old launcher", path.read_bytes())

    def test_path_note_only_when_launcher_folder_is_absent(self):
        original = os.environ.get("PATH")
        directory = self.home / ".claude/local/bin"
        try:
            for system in ("linux", "darwin", "windows"):
                self.machine["os"] = system
                for present in (False, True):
                    with self.subTest(system=system, present=present):
                        entry = str(directory if present else self.home / "other")
                        os.environ["PATH"] = entry.swapcase() if system == "windows" else entry
                        result, output = self.run_proxy_install(dry_run=True)
                        self.assertEqual(result, 0, output)
                        self.assertEqual("proxy launchers in" in output, not present)
        finally:
            if original is None:
                os.environ.pop("PATH", None)
            else:
                os.environ["PATH"] = original

    def test_path_note_checks_precedence_and_expands_entries(self):
        directory = self.home / ".claude/local/bin"
        for system, suffix in (("linux", ""), ("darwin", ""), ("windows", ".exe"), ("windows", ".cmd")):
            real_dir = self.home / (system + (suffix or "-plain"))
            real_dir.mkdir()
            binary = real_dir / ("codex" + suffix)
            binary.write_bytes(b"binary placeholder")
            if os.name != "nt":
                os.chmod(binary, 0o755)
            self.machine["os"] = system
            for entries, warning in (
                (["$PROXY_TEST_REAL", "~/.claude/local/bin"], True),
                (["~/.claude/local/bin", "$PROXY_TEST_REAL"], False),
                (["$PROXY_TEST_REAL"], True),
                (["$PROXY_TEST_REAL", "~/.claude/local/bin", "$PROXY_TEST_REAL"], True),
            ):
                with self.subTest(system=system, suffix=suffix, entries=entries), mock.patch.dict(os.environ, {
                    "HOME": str(self.home), "USERPROFILE": str(self.home),
                    "PROXY_TEST_REAL": str(real_dir), "PATH": os.pathsep.join(entries),
                }):
                    result, output = self.run_proxy_install(dry_run=True)
                    self.assertEqual(result, 0, output)
                    message = f"proxy launchers in {directory}: this folder must come before {real_dir} on PATH, or the bare claude and codex skip the pool"
                    self.assertEqual(message in output, warning)
                    self.assertEqual("proxy launchers in" in output, warning)

    def test_path_note_skips_managed_launchers(self):
        earlier = self.home / "earlier"
        earlier.mkdir()
        (earlier / "codex").write_bytes(b"# Written by install.py from the machine's proxy block\n")
        if os.name != "nt":
            os.chmod(earlier / "codex", 0o755)
        directory = self.home / ".claude/local/bin"
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join((str(earlier), str(directory)))}):
            result, output = self.run_proxy_install(dry_run=True)
        self.assertEqual(result, 0, output)
        self.assertNotIn("proxy launchers in", output)

    def test_cmd_lookup_restores_path_and_preserves_arguments(self):
        self.machine["os"] = "windows"
        self.assertEqual(self.run_proxy_install()[0], 0)
        directory = self.home / ".claude/local/bin"
        for name in ("claude", "codex"):
            content = (directory / (name + ".cmd")).read_text()
            lookups = [content.index(f"where $PATH:{name}{suffix} 2") for suffix in (".exe", ".cmd", "")]
            self.assertEqual(lookups, sorted(lookups))
            self.assertEqual(content.count('do if not defined real set "real=%%R"'), 3)
            saved = content.index('set "proxy_orig_path=%PATH%"')
            stripped = content.index('set "PATH=%proxy_path%"')
            restored = content.index('set "PATH=%proxy_orig_path%"')
            self.assertLess(saved, stripped)
            self.assertLess(stripped, lookups[0])
            self.assertLess(lookups[-1], restored)
            self.assertLess(restored, content.index("if defined real goto resolved"))
            self.assertLess(restored, content.index('"%real%" '))
            self.assertNotIn('call "', content)
            self.assertIn('"%real%" %*\nexit /b %errorlevel%', content)
            alias = (directory / (name + "-proxy.cmd")).read_text()
            self.assertNotIn('call "', alias)
            self.assertTrue(alias.endswith(f'"%~dp0{name}.cmd" %*\n'))

    def test_codex_launchers_use_environment_key(self):
        self.machine["os"] = "windows"
        self.assertEqual(self.run_proxy_install()[0], 0)
        directory = self.home / ".claude/local/bin"
        for suffix in ("", ".cmd"):
            content = (directory / ("codex" + suffix)).read_text()
            self.assertNotIn(self.key, content)
            self.assertIn("model_providers.cliproxyapi.env_key=", content)
            self.assertIn("model_providers.cliproxyapi.requires_openai_auth=false", content)
            self.assertNotIn("model_providers.cliproxyapi.experimental_bearer_token=", content)
            self.assertIn("experimental_bearer_token", content)
            self.assertEqual(content.count("codex_login=off"), 1)
            if suffix:
                self.assertIn('endlocal & set "CLIPROXY_API_KEY=%tok%" & (if not defined RUST_LOG set "RUST_LOG=error,codex_login=off") & "%real%" %sub% -c ', content)
                marker, token, own_args = '"%real%"', "%tok%", "%*"
                env_key = r'env_key=\"CLIPROXY_API_KEY\"'
            else:
                self.assertIn('RUST_LOG="${RUST_LOG:-error,codex_login=off}" CLIPROXY_API_KEY="$tok" exec "$real"', content)
                marker, token, own_args = 'exec "$real"', "$tok", '"$@"'
                env_key = 'env_key="CLIPROXY_API_KEY"'
            pool_invocations = 0
            for line in content.splitlines():
                if marker not in line:
                    continue
                invocation = line.split(marker, 1)[1].strip()
                self.assertNotIn(token, invocation)
                if invocation == own_args:
                    self.assertNotIn("env_key", line)
                    self.assertNotIn(token, line)
                    self.assertNotIn("RUST_LOG", line)
                else:
                    self.assertIn(env_key, invocation)
                    pool_invocations += 1
            self.assertEqual(pool_invocations, 1)

    def test_codex_launchers_place_overrides_after_subcommands(self):
        self.machine["os"] = "windows"
        self.assertEqual(self.run_proxy_install()[0], 0)
        directory = self.home / ".claude/local/bin"
        shell = (directory / "codex").read_text()
        self.assertIn('CLIPROXY_API_KEY="$tok" exec "$real" ${sub:+"$sub"} ${nested:+"$nested"} -c ', shell)
        self.assertIn('""|-*|help|', shell)
        batch = (directory / "codex.cmd").read_text()
        captures = [line for line in batch.splitlines() if line.startswith("for /f ") and '"!args!"' in line]
        self.assertEqual(len(captures), 2)
        for capture in captures:
            self.assertIn("eol=", capture)
            self.assertRegex(capture, 'delims=[ \\t]*\\t[ \\t]*"')
        self.assertRegex(batch, r'if /i "!sub!"=="help" goto proxy_root\w*')
        self.assertRegex(batch, r'"%real%" %sub% -c [^\r\n]+ %rest%')
        self.assertEqual(batch.count('endlocal & set "CLIPROXY_API_KEY=%tok%"'), 1)
        for name in ("claude", "codex"):
            self.assertIn('call curl -sf -m 2', (directory / (name + ".cmd")).read_text())
        for content, marker, token in ((shell, 'exec "$real"', "$tok"), (batch, '"%real%"', "%tok%")):
            self.assertNotIn(self.key, content)
            for line in content.splitlines():
                if marker in line:
                    self.assertNotIn(token, line.split(marker, 1)[1])

    @unittest.skipUnless(native_shell("sh"), "requires a native POSIX sh on PATH, not a WSL launcher")
    def test_codex_shell_launcher_argument_placement(self):
        self.machine["os"] = "linux"
        binary = self.home / "real codex"
        self.machine["proxy"]["codex_command"] = str(binary)
        self.assertEqual(self.run_proxy_install()[0], 0)
        binary.write_text('#!/bin/sh\nprintf \'%s\\n\' "$@"\n', encoding="utf-8", newline="\n")
        binary.chmod(0o755)
        environment = self._probe_environment("curl", "#!/bin/sh\nexit 0\n")
        shell = native_shell("sh")
        launcher = (self.home / ".claude/local/bin/codex").as_posix()
        command = [shell, launcher]
        if os.name == "nt":
            # Keep the probe first and supply the POSIX tools when sh starts directly on Windows.
            probe_dir = environment["PATH"].split(os.pathsep, 1)[0]
            command = [
                shell, "-c", 'probe_dir=$(cd "$1" && pwd) || exit; export PATH="$probe_dir:/usr/bin:$PATH"; shift; exec /bin/sh "$@"',
                "sh", probe_dir, launcher,
            ]
        overrides = []
        for value in self.module.codex_proxy_overrides("http://127.0.0.1:8317"):
            overrides.extend(["-c", value])
        for arguments, expected in (
            (["exec", "-", "-m", "x"], ["exec"] + overrides + ["-", "-m", "x"]),
            (["exec", "resume", "abc"], ["exec", "resume"] + overrides + ["abc"]),
            (["-m", "x"], overrides + ["-m", "x"]),
            ([], overrides),
            (["resume", "abc"], ["resume"] + overrides + ["abc"]),
            (["exec", "two words", ""], ["exec"] + overrides + ["two words", ""]),
            (["fix a&b"], overrides + ["fix a&b"]),
            (["two words prompt"], overrides + ["two words prompt"]),
            (['say "hi"'], overrides + ['say "hi"']),
            (["two\twords"], overrides + ["two\twords"]),
            (["help"], overrides + ["help"]),
            (["help", "exec"], overrides + ["help", "exec"]),
            (["exec", "review", "x"], ["exec", "review"] + overrides + ["x"]),
            (["exec", "fork", "abc"], ["exec", "fork"] + overrides + ["abc"]),
            (["-m", "x", "exec"], overrides + ["-m", "x", "exec"]),
            (["exec", "--json", "resume", "abc"], ["exec"] + overrides + ["--json", "resume", "abc"]),
        ):
            with self.subTest(arguments=arguments):
                result = subprocess.run(
                    [*command, *arguments],
                    env=environment, capture_output=True, text=True, timeout=scaled(10),
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("codex via the proxy pool", result.stderr)
                self.assertEqual(result.stdout.splitlines(), expected)

    @unittest.skipUnless(os.name == "nt", "requires Windows cmd.exe")
    def test_codex_cmd_launcher_argument_placement(self):
        self.machine["os"] = "windows"
        binary = self.home / "real codex.cmd"
        self.machine["proxy"]["codex_command"] = str(binary)
        self.assertEqual(self.run_proxy_install()[0], 0)
        native_probe = self.home / "native arguments.py"
        native_output = self.home / "native arguments.json"
        native_probe.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
        binary.write_text(f'''@echo off
setlocal DisableDelayedExpansion
"{sys.executable}" "{native_probe}" %* > "{native_output}"
:loop
if [%1]==[] goto done
echo(%1
shift
goto loop
:done
echo %CLIPROXY_API_KEY%
''', encoding="utf-8", newline="\r\n")
        environment = self._probe_environment("curl.cmd", "@exit /b 0\n")
        overrides = []
        native_overrides = []
        for value in self.module.codex_proxy_overrides("http://127.0.0.1:8317"):
            overrides.extend(["-c", '"' + value.replace('"', r'\"') + '"'])
            native_overrides.extend(["-c", value])
        launcher = self.home / ".claude/local/bin/codex.cmd"
        for arguments, prefix, remainder, native_remainder in (
            ("exec - -m x", ["exec"], ["-", "-m", "x"], ["-", "-m", "x"]),
            ("exec resume abc", ["exec", "resume"], ["abc"], ["abc"]),
            ("-m x", [], ["-m", "x"], ["-m", "x"]),
            ("", [], [], []),
            ('exec - -c model_reasoning_effort="high" --sandbox workspace-write', ["exec"],
             ["-", "-c", "model_reasoning_effort", '"high"', "--sandbox", "workspace-write"],
             ["-", "-c", "model_reasoning_effort=high", "--sandbox", "workspace-write"]),
            ("exec resume", ["exec", "resume"], [], []),
            ("app-server", ["app-server"], [], []),
            ('exec "a&b"', ["exec"], ['"a&b"'], ["a&b"]),
            (r'exec "C:\Program Files (x86)\x"', ["exec"], [r'"C:\Program Files (x86)\x"'], [r'C:\Program Files (x86)\x']),
            ("exec", ["exec"], [], []),
            ('exec resume "a&b"', ["exec", "resume"], ['"a&b"'], ["a&b"]),
            ('exec "a|b"', ["exec"], ['"a|b"'], ["a|b"]),
            ('exec "a(b)c"', ["exec"], ['"a(b)c"'], ["a(b)c"]),
            ('exec "a=b,c;d"', ["exec"], ['"a=b,c;d"'], ["a=b,c;d"]),
            ('exec "a""b"', ["exec"], ['"a""b"'], ['a"b']),
            ('exec "a!PATH!b"', ["exec"], ['"a!PATH!b"'], ["a!PATH!b"]),
            ('exec resume "a!PATH!b"', ["exec", "resume"], ['"a!PATH!b"'], ["a!PATH!b"]),
            ('"fix a&b"', [], ['"fix a&b"'], ["fix a&b"]),
            ('"two words prompt"', [], ['"two words prompt"'], ["two words prompt"]),
            ('"a(b)c"', [], ['"a(b)c"'], ["a(b)c"]),
            ('"a!PATH!b"', [], ['"a!PATH!b"'], ["a!PATH!b"]),
            ('"exec"', [], ['"exec"'], ["exec"]),
            ('fi"x a&b"', [], ['fi"x a&b"'], ["fix a&b"]),
            ("help", [], ["help"], ["help"]),
            ("help exec", [], ["help", "exec"], ["help", "exec"]),
            ("exec\t-", ["exec"], ["-"], ["-"]),
            ('exec "a\tb"', ["exec"], ['"a\tb"'], ["a\tb"]),
            ("exec ;x y", ["exec"], ["x", "y"], [";x", "y"]),
            (";x y", ["x"], ["y"], ["y"]),
            ("exec review x", ["exec", "review"], ["x"], ["x"]),
            ("exec fork abc", ["exec", "fork"], ["abc"], ["abc"]),
            ("-m x exec", [], ["-m", "x", "exec"], ["-m", "x", "exec"]),
            ("exec --json resume abc", ["exec"], ["--json", "resume", "abc"], ["--json", "resume", "abc"]),
            (r'exec "say \"hi there\""', ["exec"], [r'"say \"hi', r'there\""'], ['say "hi there"']),
            ('exec fi"x y"', ["exec"], ['fi"x y"'], ["fix y"]),
            ('exec "a  b" last', ["exec"], ['"a  b"', "last"], ["a  b", "last"]),
            ("exec,resume abc", ["exec", "resume"], ["abc"], ["abc"]),
            ("exec;resume abc", ["exec", "resume"], ["abc"], ["abc"]),
            ("exec=resume abc", ["exec", "resume"], ["abc"], ["abc"]),
        ):
            with self.subTest(arguments=arguments):
                result = subprocess.run(
                    f'cmd.exe /d /c ""{launcher}" {arguments}"',
                    env=environment, capture_output=True, text=True, timeout=scaled(15),
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("codex via the proxy pool", result.stderr)
                self.assertEqual(result.stdout.splitlines().count(self.key), 1)
                self.assertEqual(result.stdout.splitlines(), prefix + overrides + remainder + [self.key])
                native_prefix = {
                    ";x y": [";x"], "exec,resume abc": ["exec,resume"],
                    "exec;resume abc": ["exec;resume"], "exec=resume abc": ["exec=resume"],
                }.get(arguments, prefix)
                self.assertEqual(json.loads(native_output.read_text()), native_prefix + native_overrides + native_remainder)

    @unittest.skipUnless(os.name == "nt", "requires Windows cmd.exe")
    def test_claude_cmd_launcher_returns_from_probe_shim(self):
        self.machine["os"] = "windows"
        binary = self.home / "real claude.cmd"
        self.machine["proxy"]["claude_command"] = str(binary)
        self.assertEqual(self.run_proxy_install()[0], 0)
        binary.write_text('@echo off\necho %ANTHROPIC_BASE_URL%\necho %ANTHROPIC_AUTH_TOKEN%\n', encoding="utf-8", newline="\r\n")
        environment = self._probe_environment("curl.cmd", "@exit /b 0\n")
        launcher = self.home / ".claude/local/bin/claude.cmd"
        result = subprocess.run(
            f'cmd.exe /d /c ""{launcher}""',
            env=environment, capture_output=True, text=True, timeout=scaled(15),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("claude via the proxy pool", result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["http://127.0.0.1:8317", self.key])

    def test_key_rejects_characters_outside_plain_key_alphabet(self):
        path = self.home / "client.key"
        for character in ("&", "|", "<", ">", "%", "^", '"', " ", "\t", "\n", "\x00", "\u00e9"):
            with self.subTest(character=character):
                path.write_text(self.key + character + "bad\n", encoding="utf-8")
                result, output = self.run_proxy_install()
                self.assertEqual(result, 2, output)
                self.assertIn(f"install refused: proxy key file holds characters outside letters, digits, dash and underscore: {path}", output)
                self.assertFalse((self.home / ".claude").exists())
        path.write_text("abc_123-XYZ\n", encoding="utf-8")
        self.assertEqual(self.run_proxy_install()[0], 0)

    def test_commands_expand_home_environment_and_relative_paths(self):
        self.machine["os"] = "windows"
        self.machine["proxy"].update({
            "claude_command": "~/.local/share/claude/claude",
            "codex_command": "$PROXY_TEST_COMMANDS/codex.cmd",
        })
        with mock.patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home), "PROXY_TEST_COMMANDS": "real commands",
        }):
            self.assertEqual(self.run_proxy_install()[0], 0)
        for name, expected in (
            ("claude", self.home / ".local/share/claude/claude"),
            ("codex", self.home / "real commands/codex.cmd"),
        ):
            directory = self.home / ".claude/local/bin"
            self.assertIn(expected.as_posix(), (directory / name).read_text())
            self.assertIn(f'set "real={expected}"', (directory / (name + ".cmd")).read_text())

    def test_custom_paths_commands_and_https(self):
        self.machine["proxy"].update({
            "bin_dir": "custom bin", "claude_command": "/opt/real cli/claude",
            "codex_command": "/opt/real cli/codex", "scheme": "https", "port": 443,
            "key_file": str(self.home / "client.key"),
        })
        self.assertEqual(self.run_proxy_install()[0], 0)
        self.assertIn("https://127.0.0.1:443", (self.home / ".claude-proxy/settings.json").read_text())
        for name in ("claude", "codex"):
            content = (self.home / "custom bin" / name).read_text()
            expected = self.module.proxy_path(f"/opt/real cli/{name}", self.home).as_posix()
            self.assertIn(f"real='{expected}'", content)
        self.assertEqual(self.module.proxy_path("~/key", self.home), Path("~/key").expanduser().resolve())

    def test_launchers_have_bypass_probe_overrides_and_force_aliases(self):
        self.assertEqual(self.run_proxy_install()[0], 0)
        directory = self.home / ".claude/local/bin"
        for name in ("claude", "codex"):
            content = (directory / name).read_text()
            self.assertIn("curl -sf -m 2", content)
            self.assertIn("Authorization: Bearer $tok", content)
            self.assertIn("http://127.0.0.1:8317/v1/models", content)
            self.assertIn('if [ "$HARNESS_PROXY" = "off" ]', content)
            self.assertIn('echo "proxy unreachable" >&2', content)
            self.assertIn(f"proxy down, {name} on this device's own login", content)
            self.assertIn(f"{name}: real binary not found on PATH", content)
            self.assertIn('HARNESS_PROXY=force exec "$(dirname "$0")/' + name, (directory / (name + "-proxy")).read_text())
        claude = (directory / "claude").read_text()
        codex = (directory / "codex").read_text()
        self.assertIn("ANTHROPIC_BASE_URL+x", claude)
        self.assertNotIn("CLAUDE_CONFIG_DIR=", claude)
        self.assertIn("CODEX_HOME+x", codex)
        self.assertIn("OPENAI_BASE_URL+x", codex)
        self.assertNotIn("CODEX_HOME=", codex)
        self.assertIn('RUST_LOG="${RUST_LOG:-error,codex_login=off}"', codex)
        self.assertEqual(codex.count("codex_login=off"), 1)
        for key in ("name", "base_url", "model_catalog_url", "wire_api", "requires_openai_auth", "supports_websockets", "env_key"):
            self.assertIn("model_providers.cliproxyapi." + key, codex)

    def test_bundle_instructions_only_with_proxy(self):
        plain = self.module.bundle_install_text("probe", "date", "commit", "gate")
        self.assertNotIn("client key", plain)
        self.assertEqual(re.findall(r"^(\d+)\. (\w+)", plain, re.MULTILINE), [
            ("1", "On"), ("2", "Dry"), ("3", "Real"), ("4", "Design"), ("5", "Restart"),
        ])
        self.machine["proxy"]["key_file"] = "~/client.key"
        text = self.module.bundle_install_text("probe", "date", "commit", "gate", machine=self.machine)
        self.assertIn("~/client.key", text)
        self.assertIn("Before running install.py", text)
        self.assertIn(".claude/local/bin", text)
        self.assertIn("must precede the real binaries on PATH", text)
        self.assertEqual(re.findall(r"^(\d+)\. (\w+)", text, re.MULTILINE), [
            ("1", "On"), ("2", "Before"), ("3", "Dry"), ("4", "Real"), ("5", "Design"), ("6", "Restart"),
        ])

    @unittest.skipUnless(BUNDLE_BUILD_TESTS, "bundle gate requires the source repository")
    def test_bundle_merges_proxy_and_gate_refuses_key(self):
        copied = self.copy_repo_without_local_machine_files("bundle-repo")
        local = copied / "machines" / f"{TEST_MACHINE}.local.json"
        local.write_text(json.dumps({"os": "linux", "proxy": {"host": "127.0.0.1", "key_file": "~/client.key"}}))
        output = self.base / "bundle.zip"
        result = self.run_bundle(copied, output)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        with zipfile.ZipFile(output) as bundle:
            self.assertIn("~/client.key", bundle.read("INSTALL.md").decode())
            self.assertFalse(any(name.endswith("client.key") for name in bundle.namelist()))
        (copied / "claude/CLAUDE.md").write_text(self.key)
        result = self.run_bundle(copied, self.base / "refused.zip")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("GATE claude/CLAUDE.md", result.stdout)
        self.assertFalse((self.base / "refused.zip").exists())


class CommitMsgGuardTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix=TEST_TEMP_PREFIX)
        self.home = Path(self.temporary.name).resolve()

    def tearDown(self):
        self.temporary.cleanup()

    def run_guard(self, message, cwd=None):
        path = self.home / "message.txt"
        path.write_text(message, encoding="utf-8")
        environment = os.environ.copy()
        environment["CLAUDE_HOOKS_HOME"] = str(self.home)
        return subprocess.run(
            [
                sys.executable,
                str(HOOK_DIR / "commit_msg_guard.py"),
                "--check-only",
                str(path),
            ],
            cwd=cwd or REPO,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=scaled(5),
            check=False,
        )

    def write_machine(self, value):
        local = self.home / ".claude" / "local"
        local.mkdir(parents=True, exist_ok=True)
        (local / "machine.json").write_text(json.dumps(value), encoding="utf-8")

    def git_repo(self, expected):
        repo = self.home / "repo"
        subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
        subprocess.run(
            ["git", "config", "user.email", "a@b.c"], cwd=repo, check=True
        )
        self.write_machine({"identities": {str(repo): expected}})
        return repo

    def test_attribution_trailer_is_rejected(self):
        result = self.run_guard("Subject\nCo-Authored-By: X <x@y>\n")
        self.assertEqual(result.returncode, 1)
        self.assertIn("line 2", result.stderr)

    def test_clean_message_is_accepted(self):
        result = self.run_guard("Clean subject\n")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_robot_generated_line_is_rejected(self):
        result = self.run_guard("Subject\n\N{ROBOT FACE} Generated by a tool\n")
        self.assertEqual(result.returncode, 1)
        self.assertIn("line 2", result.stderr)

    def test_extra_machine_regex_is_rejected(self):
        self.write_machine({"commit_msg_deny_regex": [r"ticket-[0-9]+"]})
        result = self.run_guard("Fix ticket-123\n")
        self.assertEqual(result.returncode, 1)
        self.assertIn("ticket-[0-9]+", result.stderr)

    def test_identity_mismatch_is_rejected(self):
        repo = self.git_repo("x@y.z")
        result = self.run_guard("Clean subject\n", cwd=repo)
        self.assertEqual(result.returncode, 1)
        self.assertIn("expects x@y.z", result.stderr)

    def test_matching_identity_is_accepted(self):
        repo = self.git_repo("a@b.c")
        result = self.run_guard("Clean subject\n", cwd=repo)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_todo_identity_is_skipped(self):
        repo = self.git_repo("TODO-client-email")
        result = self.run_guard("Clean subject\n", cwd=repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("skipped", result.stderr)

    def test_missing_machine_is_accepted(self):
        result = self.run_guard("Clean subject\n")
        self.assertEqual(result.returncode, 0, result.stderr)


class GhCredentialHelperTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix=TEST_TEMP_PREFIX)
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.log = self.base / "argv.jsonl"
        self.script = self.bin / "fake_gh.py"
        self.script.write_text(
            "import json, os, sys\n"
            "with open(os.environ['GH_TEST_LOG'], 'a') as handle:\n"
            "    handle.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "if sys.argv[1:4] == ['auth', 'token', '--user'] and sys.argv[4] == 'known' and sys.argv[-1] == 'github.com':\n"
            "    print('TEST_TOKEN_PLACEHOLDER')\n"
            "else:\n"
            "    print('TEST_ERROR_PLACEHOLDER', file=sys.stderr)\n"
            "    sys.exit(1)\n",
            encoding="utf-8",
        )
        launcher = self.bin / ("gh.bat" if os.name == "nt" else "gh")
        if os.name == "nt":
            launcher.write_text(f'@echo off\n"{sys.executable}" "{self.script}" %*\n', encoding="utf-8")
        else:
            launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{self.script}" "$@"\n', encoding="utf-8")
            launcher.chmod(0o755)
        self.environment = dict(os.environ, PATH=str(self.bin), GH_TEST_LOG=str(self.log))

    def invoke(self, operation="get", username="known", host="github.com"):
        request = f"protocol=https\nhost={host}\n"
        if username is not None:
            request += f"username={username}\n"
        return subprocess.run(
            [sys.executable, "-I", str(HOOK_DIR / "gh_credential_helper.py"), operation],
            input=request + "\n", env=self.environment, capture_output=True, text=True, timeout=scaled(10),
        )

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_git_credential_fill_uses_installed_helper(self):
        spec = importlib.util.spec_from_file_location("install", REPO / "install.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        home = self.base / "home with spaces"
        home.mkdir()
        installer = module.Installer(home, REPO, False)
        installer.copy_file(HOOK_DIR / "gh_credential_helper.py", home / ".claude/hooks/gh_credential_helper.py")
        installer.write_bytes(home / ".gitconfig", b'[credential "https://github.com"]\n\thelper = !echo password=WRONG_TEST_PLACEHOLDER\n')
        system_config = home / "system.gitconfig"
        installer.write_bytes(system_config, b"[credential]\n\thelper = !echo password=WRONG_TEST_PLACEHOLDER\n")
        module.install_gh_credentials(installer, {"gh_account": "known"})
        environment = {key: value for key, value in self.environment.items() if not key.startswith("GIT_CONFIG")}
        environment.update(HOME=str(home), GIT_CONFIG_SYSTEM=str(system_config), GIT_CONFIG_GLOBAL=str(home / ".gitconfig"), GIT_TERMINAL_PROMPT="0")
        environment["PATH"] += os.pathsep + os.environ.get("PATH", "")
        result = subprocess.run([shutil.which("git"), "credential", "fill"], cwd=home, input="protocol=https\nhost=github.com\n\n", env=environment, capture_output=True, text=True, timeout=scaled(10))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("username=known\npassword=TEST_TOKEN_PLACEHOLDER\n", result.stdout)
        self.assertEqual(self.calls(), [["auth", "token", "--user", "known", "--hostname", "github.com"]])

    def test_username_returns_credentials(self):
        for host in ("github.com", "gist.github.com"):
            with self.subTest(host=host):
                result = self.invoke(host=host)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertEqual(result.stdout, "username=known\npassword=TEST_TOKEN_PLACEHOLDER\n\n")
                self.assertEqual(self.calls()[-1], ["auth", "token", "--user", "known", "--hostname", "github.com"])

    def test_unknown_login_is_silent(self):
        result = self.invoke(username="unknown")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_gh_failure_is_silent(self):
        self.script.write_text("import sys\nprint('TEST_SECRET_PLACEHOLDER')\nprint('TEST_SECRET_PLACEHOLDER', file=sys.stderr)\nsys.exit(1)\n", encoding="utf-8")
        result = self.invoke()
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_no_username_is_silent(self):
        result = self.invoke(username=None)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual(self.calls(), [])

    def test_no_gh_is_silent(self):
        self.environment["PATH"] = ""
        result = self.invoke()
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual(self.calls(), [])

    def test_store_and_erase_are_silent(self):
        for operation in ("store", "erase"):
            result = self.invoke(operation)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual(self.calls(), [])

    def test_other_host_is_silent(self):
        result = self.invoke(host="example.invalid")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual(self.calls(), [])

    def test_timeout_is_silent(self):
        spec = importlib.util.spec_from_file_location("gh_credential_helper", HOOK_DIR / "gh_credential_helper.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with mock.patch.object(module.sys, "argv", ["helper", "get"]), mock.patch.object(module.sys, "stdin", io.StringIO("host=github.com\nusername=known\n\n")), mock.patch.object(module.shutil, "which", return_value="gh"), mock.patch.object(module.subprocess, "run", side_effect=subprocess.TimeoutExpired("gh", 10)) as run, contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(module.main(), 0)
            self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))
            self.assertEqual(run.call_args.kwargs["timeout"], 10)


class GitHooksInstallTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix=TEST_TEMP_PREFIX)
        self.base = Path(self.temporary.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        self.repo = self.base / "repo"
        subprocess.run(["git", "init", str(self.repo)], capture_output=True, check=True)

    def tearDown(self):
        self.temporary.cleanup()

    def run_install(self, path_value="", gitleaks=None):
        environment = os.environ.copy()
        environment["PATH"] = path_value
        command = [
            sys.executable,
            str(REPO / "install.py"),
            "--git-hooks",
            str(self.repo),
            "--home",
            str(self.home),
        ]
        if gitleaks is not None:
            command.extend(["--gitleaks", str(gitleaks)])
        return subprocess.run(
            command,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=scaled(5),
            check=False,
        )

    def make_gitleaks(self):
        binary = self.base / ("gitleaks.bat" if os.name == "nt" else "gitleaks")
        if os.name == "nt":
            binary.write_text(
                '@echo off\nif "%1"=="version" echo v8.20.0\n', encoding="utf-8"
            )
        else:
            binary.write_text(
                '#!/bin/sh\n[ "$1" = version ] && echo v8.20.0\n', encoding="utf-8"
            )
            os.chmod(binary, 0o755)
        return binary

    def test_commit_message_hook_is_written(self):
        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        hook = self.repo / ".git" / "hooks" / "commit-msg"
        lines = hook.read_text(encoding="utf-8").splitlines()
        self.assertIn("commit_msg_guard.py", lines[1])

    def test_new_gitleaks_command_is_written(self):
        binary = self.make_gitleaks()
        result = self.run_install(str(binary.parent))
        self.assertEqual(result.returncode, 0, result.stderr)
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        expected = str(binary.resolve()).replace("\\", "/")
        self.assertIn(
            f'exec "{expected}" git --pre-commit', hook.read_text(encoding="utf-8")
        )

        hook.unlink()
        override = self.run_install(gitleaks=binary)
        self.assertEqual(override.returncode, 0, override.stderr)
        self.assertIn(
            f'exec "{expected}" git --pre-commit', hook.read_text(encoding="utf-8")
        )

    def test_absent_gitleaks_skips_pre_commit(self):
        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.repo / ".git" / "hooks" / "pre-commit").exists())
        self.assertIn("gitleaks not on PATH", result.stdout)

    def test_second_run_does_not_add_backup(self):
        hook = self.repo / ".git" / "hooks" / "commit-msg"
        hook.write_text("old hook\n", encoding="utf-8")
        first = self.run_install()
        second = self.run_install()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(len(list(hook.parent.glob("commit-msg.backup-*"))), 1)


class CheckWritingTests(unittest.TestCase):
    def setUp(self):
        if not (REPO / "tools" / "check_writing.py").is_file():
            self.skipTest("writing checker is absent from the repository")
        self.temporary = tempfile.TemporaryDirectory(prefix=TEST_TEMP_PREFIX)
        self.base = Path(self.temporary.name).resolve()

    def tearDown(self):
        self.temporary.cleanup()

    def run_checker(self, path):
        return subprocess.run(
            [sys.executable, str(REPO / "tools" / "check_writing.py"), str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=scaled(5),
            check=False,
        )

    def test_four_writing_findings(self):
        path = self.base / "findings.md"
        path.write_text(
            "A dash \N{EM DASH} here\nWe delve here.\nWait\N{HORIZONTAL ELLIPSIS}\n| cell... |\n",
            encoding="utf-8",
        )
        result = self.run_checker(path)
        self.assertEqual(result.returncode, 1)
        self.assertIn("4 findings in 1 files", result.stdout)

    def test_code_fence_skips_two_rules(self):
        path = self.base / "fenced.md"
        path.write_text(
            "```text\nA dash \N{EM DASH} here\nWe delve here.\nWait\N{HORIZONTAL ELLIPSIS}\n"
            "| cell... |\n```\n",
            encoding="utf-8",
        )
        result = self.run_checker(path)
        self.assertEqual(result.returncode, 1)
        self.assertIn("1 findings in 1 files", result.stdout)

    def test_yaml_description_markdown(self):
        path = self.base / "value.yml"
        path.write_text(
            'description: "Uses **bold** and `code`"\n', encoding="utf-8"
        )
        result = self.run_checker(path)
        self.assertEqual(result.returncode, 1)
        self.assertIn("1 findings in 1 files", result.stdout)
        self.assertIn("markdown-in-descriptions", result.stdout)

    def test_clean_file(self):
        path = self.base / "clean.md"
        path.write_text("Plain, direct prose.\n", encoding="utf-8")
        result = self.run_checker(path)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("0 findings in 1 files", result.stdout)

    def test_hard_wrap_design_template_and_body_prose(self):
        path = self.base / "DESIGN.md"
        text = (REPO / "templates" / "DESIGN.md").read_text(encoding="utf-8")
        for body in ("", WRAPPED):
            with self.subTest(body=body):
                path.write_text(text + body, encoding="utf-8")
                result = subprocess.run(
                    [sys.executable, str(REPO / "tools" / "check_writing.py"),
                     "-" * 2 + "rules", "hard-wrap", str(path)],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=scaled(5), check=False,
                )
                expected = [f"{int(bool(body))} findings in 1 files"]
                if body:
                    expected.insert(0, f"{path}:{len(text.splitlines()) + 1}: hard-wrap: {WRAPPED.splitlines()[0]}")
                self.assertEqual(result.returncode, int(bool(body)), result.stderr)
                self.assertEqual(result.stdout.splitlines(), expected)

    def test_command_options_are_not_dash_findings(self):
        path = self.base / "options.md"
        path.write_text("Use --flag and --dry-run in prose.\n", encoding="utf-8")
        result = self.run_checker(path)
        self.assertEqual(result.returncode, 0, result.stdout)


WRAPPED = (
    "This paragraph has been split across several lines\n"
    "and its next line continues the same thought\n"
    "with a final line ending the paragraph."
)


class HardWrapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        checker = REPO / "tools" / "check_writing.py"
        if not checker.is_file():
            raise unittest.SkipTest("writing checker is absent from the repository")
        spec = importlib.util.spec_from_file_location("check_writing", checker)
        cls.check_writing = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.check_writing)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix=TEST_TEMP_PREFIX)
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()

    def test_wrapped_paragraph_is_reported_once(self):
        self.assertEqual(
            self.check_writing.hard_wrap_findings(WRAPPED),
            [(1, WRAPPED.splitlines()[0])],
        )

    def test_sentences_on_separate_lines_are_clean(self):
        text = "This sentence ends with a full stop.\nand this sentence does too."
        self.assertEqual(self.check_writing.hard_wrap_findings(text), [])

    def test_list_items_are_clean(self):
        for marker in ("-", "*", "+", "1.", "  - [ ]", "  - [x]"):
            with self.subTest(marker=marker):
                text = marker + " " + WRAPPED.splitlines()[0] + "\nand a continuation."
                self.assertEqual(self.check_writing.hard_wrap_findings(text), [])

    def test_fenced_blocks_are_clean(self):
        for marker in ("```", "~~~~"):
            with self.subTest(marker=marker):
                text = marker + "text\n" + WRAPPED + "\n" + marker
                self.assertEqual(self.check_writing.hard_wrap_findings(text), [])

    def test_fence_closing_matches_marker_and_length(self):
        text = "````text\n```\n" + WRAPPED + "\n~~~~\n" + WRAPPED
        self.assertEqual(self.check_writing.hard_wrap_findings(text), [])
        text += "\n````\n\n" + WRAPPED
        self.assertEqual(self.check_writing.hard_wrap_findings(text)[0][0], 12)

    def test_table_and_quote_are_clean(self):
        for marker in ("|", ">"):
            with self.subTest(marker=marker):
                text = "\n".join(marker + " " + line for line in WRAPPED.splitlines())
                self.assertEqual(self.check_writing.hard_wrap_findings(text), [])

    def test_explicit_line_breaks_are_clean(self):
        for ending in ("  ", "\\"):
            with self.subTest(ending=ending):
                text = ending.join([WRAPPED.splitlines()[0], "\nand a continuation."])
                self.assertEqual(self.check_writing.hard_wrap_findings(text), [])

    def test_front_matter_is_clean(self):
        text = "-" * 3 + "\ndescription: >\n" + "\n".join("  " + line for line in WRAPPED.splitlines()) + "\n" + "-" * 3
        self.assertEqual(self.check_writing.hard_wrap_findings(text), [])
        self.assertEqual(self.check_writing.hard_wrap_findings(text + "\n\n" + WRAPPED)[0][0], 8)

    def test_design_template_is_clean(self):
        text = (REPO / "templates" / "DESIGN.md").read_text(encoding="utf-8")
        self.assertEqual(self.check_writing.hard_wrap_findings(text), [])

    def test_measured_design_front_matter_false_positives(self):
        name = 'name: "Sample country indicators"'
        scale = "  scale: [4, 8, 12, 16, 20, 24, 32, 40, 44, 48, 56, 64, 96]"
        for line_number, token in ((3, name), (4, name), (113, scale), (136, scale)):
            with self.subTest(line_number=line_number):
                lines = ["-" * 3, "# Sample design tokens"] + [""] * (line_number - 3)
                if token == scale:
                    lines[-1] = "spacing:"
                lines += [token, "version: 1"]
                lines += [""] * max(0, 76 - len(lines))
                lines += ["-" * 3, "", "# Sample design"]
                self.assertEqual(self.check_writing.hard_wrap_findings("\n".join(lines)), [])
                lines[0] = lines[-3] = ""
                self.assertEqual(
                    self.check_writing.hard_wrap_findings("\n".join(lines)),
                    [(line_number, token.strip())],
                )

    def test_front_matter_short_keys_and_long_list_are_clean(self):
        tokens = 'name: "Sample country indicators"\nversion: 1\nbase_unit: 4\n'
        tokens += "scale: [" + ", ".join(str(value) for value in range(4, 200, 4)) + "]\nradius: 4"
        self.assertEqual(self.check_writing.hard_wrap_findings(tokens), [(1, tokens.splitlines()[0])])
        for closing in ("-" * 3, "." * 3):
            with self.subTest(closing=closing):
                text = "-" * 3 + "\n" + tokens + "\n" + closing + "\n"
                self.assertEqual(self.check_writing.hard_wrap_findings(text), [])
                self.assertEqual(
                    self.check_writing.hard_wrap_findings(text + WRAPPED),
                    [(len(text.splitlines()) + 1, WRAPPED.splitlines()[0])],
                )

    def test_front_matter_strips_delimiter_lines(self):
        tokens = 'name: "Sample country indicators"\nversion: 1'
        for opening in (" " + "-" * 3, "-" * 3 + " "):
            with self.subTest(opening=opening):
                text = opening + "\n" + tokens + "\n" + "-" * 3
                self.assertEqual(self.check_writing.hard_wrap_findings(text), [])
        for closing in (" " + "-" * 3, "-" * 3 + " ", " " + "." * 3, "." * 3 + " "):
            with self.subTest(closing=closing):
                text = "-" * 3 + "\n" + tokens + "\n" + closing
                self.assertEqual(self.check_writing.hard_wrap_findings(text), [])
        text = "\n" + "-" * 3 + "\n" + tokens + "\n" + "-" * 3
        self.assertEqual(self.check_writing.hard_wrap_findings(text), [(3, tokens.splitlines()[0])])

    def test_opening_thematic_rule_does_not_hide_wrapped_prose(self):
        for prefix in ("", "title: Draft\n" + "\n" * 60):
            with self.subTest(prefix=prefix):
                text = "-" * 3 + "\n" + prefix + WRAPPED + "\n" + "-" * 3 + "\nMore text."
                self.assertEqual(
                    self.check_writing.hard_wrap_findings(text),
                    [(2 + prefix.count("\n"), WRAPPED.splitlines()[0])],
                )

    def test_unterminated_front_matter_is_checked_as_prose(self):
        text = "-" * 3 + "\n" + WRAPPED
        self.assertEqual(self.check_writing.hard_wrap_findings(text), [(2, WRAPPED.splitlines()[0])])
        text = "-" * 3 + '\nname: "Sample country indicators"\nversion: 1'
        self.assertEqual(self.check_writing.hard_wrap_findings(text), [(2, text.splitlines()[1])])

    def test_front_matter_does_not_parse_fence_markers(self):
        text = "-" * 3 + "\n  ```yaml\n" + "\n".join("  " + line for line in WRAPPED.splitlines())
        text += "\n" + "." * 3 + "\n"
        self.assertEqual(self.check_writing.hard_wrap_findings(text + WRAPPED), [(7, WRAPPED.splitlines()[0])])

    def test_fenced_yaml_between_wrapped_paragraphs(self):
        tokens = 'name: "Sample country indicators"\nversion: 1\n'
        tokens += "scale: [4, 8, 12, 16, 20, 24, 32, 40, 44, 48, 56, 64, 96]\nradius: 4"
        for marker in ("```", "~~~~"):
            for indent in range(4):
                with self.subTest(marker=marker, indent=indent):
                    fence = " " * indent + marker
                    text = WRAPPED + "\n" + fence + "yaml\n" + tokens + "\n" + fence + marker[0] + "\n"
                    self.assertEqual(
                        self.check_writing.hard_wrap_findings(text + WRAPPED),
                        [(1, WRAPPED.splitlines()[0]), (len(text.splitlines()) + 1, WRAPPED.splitlines()[0])],
                    )

    def test_fences_do_not_join_paragraph_fragments(self):
        for marker in ("```", "~~~"):
            with self.subTest(marker=marker):
                text = WRAPPED.splitlines()[0] + "\n" + marker + "yaml\n" + WRAPPED + "\n" + marker
                text += "\nand a continuation"
                self.assertEqual(self.check_writing.hard_wrap_findings(text), [])

    def test_unclosed_fences_run_to_end(self):
        for marker in ("```", "~~~~"):
            with self.subTest(marker=marker):
                text = "A clean paragraph.\n" + marker + "yaml\n" + WRAPPED
                self.assertEqual(self.check_writing.hard_wrap_findings(text), [])

    def test_short_line_is_clean(self):
        self.assertEqual(self.check_writing.hard_wrap_findings("A" * 25 + "\na continuation"), [])

    def test_length_boundaries(self):
        for length, expected in ((29, 0), (30, 1), (110, 1), (111, 0)):
            with self.subTest(length=length):
                findings = self.check_writing.hard_wrap_findings("A" * length + "\na continuation")
                self.assertEqual(len(findings), expected)
                if findings:
                    self.assertEqual(findings[0][1], "A" * length)

    def test_terminal_punctuation_is_clean(self):
        for punctuation in ".!?:;":
            for closing in ("", '"', "'", ")", "]", "*", "_"):
                with self.subTest(punctuation=punctuation, closing=closing):
                    text = "A" * 30 + punctuation + closing + "\na continuation"
                    self.assertEqual(self.check_writing.hard_wrap_findings(text), [])

    def test_multiple_closers_and_curly_quotes_are_clean(self):
        for ending in ('."', '.")', '.**', '.[^1]', '.\u201d', '.\u2019', '.\u201d)', '.**[^note]'):
            with self.subTest(ending=ending):
                text = "A" * 30 + ending + "\na continuation"
                self.assertEqual(self.check_writing.hard_wrap_findings(text), [])

    def test_setext_heading_is_clean(self):
        text = "Heading\n" + "=" * 40 + "\na paragraph below the heading."
        self.assertEqual(self.check_writing.hard_wrap_findings(text), [])

    def test_list_continuations_are_clean(self):
        text = "- A bullet\n" + "\n".join("  " + line for line in WRAPPED.splitlines())
        self.assertEqual(self.check_writing.hard_wrap_findings(text), [])

    def test_blank_line_ends_list_context(self):
        text = "- A bullet\n  A continuation.\n\n" + WRAPPED
        self.assertEqual(self.check_writing.hard_wrap_findings(text), [(4, WRAPPED.splitlines()[0])])

    def test_heading_separates_findings_without_blank_lines(self):
        text = "\n".join("## Heading\n" + WRAPPED for _ in range(3))
        self.assertEqual([line for line, _ in self.check_writing.hard_wrap_findings(text)], [2, 6, 10])

    def test_thematic_break_does_not_hide_prose(self):
        text = "-" * 3 + "\n" + WRAPPED + "\n\n" + "-" * 3 + "\n" + WRAPPED
        self.assertEqual([line for line, _ in self.check_writing.hard_wrap_findings(text)], [2, 7])

    def test_crlf_matches_lf(self):
        self.assertEqual(
            self.check_writing.hard_wrap_findings(WRAPPED.replace("\n", "\r\n")),
            self.check_writing.hard_wrap_findings(WRAPPED),
        )

    def test_trailing_newline_is_optional(self):
        self.assertEqual(self.check_writing.hard_wrap_findings(WRAPPED), [(1, WRAPPED.splitlines()[0])])
        self.assertEqual(
            self.check_writing.hard_wrap_findings(WRAPPED + "\n"),
            self.check_writing.hard_wrap_findings(WRAPPED),
        )

    def test_findings_are_sorted_by_line(self):
        path = self.base / "ordered.md"
        path.write_text(WRAPPED + "\n\nWe delve here.\n", encoding="utf-8")
        self.assertEqual(self.check_writing.inspect_file(path, self.check_writing.RULES), [
            (1, "hard-wrap", WRAPPED.splitlines()[0]),
            (5, "ai-phrasing (delve)", "We delve here."),
        ])

    def test_continuation_starts(self):
        for start, expected in (("lowercase", 1), ("The next", 0), ("AND next", 0), ("Other next", 0), ("Theatre next", 0)):
            with self.subTest(start=start):
                self.assertEqual(len(self.check_writing.hard_wrap_findings("A" * 30 + "\n" + start)), expected)

    def test_other_markdown_lines_are_clean(self):
        for line in (
            "# " + "A" * 30, "    " + "A" * 30, "\t" + "A" * 30,
            "<div>" + "A" * 30, "-" * 30, "*" * 30, "_" * 30,
            "[label]: " + "A" * 30,
        ):
            with self.subTest(line=line):
                self.assertEqual(self.check_writing.hard_wrap_findings(line + "\na continuation"), [])
                self.assertEqual(self.check_writing.hard_wrap_findings("A" * 30 + "\n" + line), [])

    def test_skipped_line_does_not_bridge_pair(self):
        text = "A" * 30 + "\n# Heading\na continuation"
        self.assertEqual(self.check_writing.hard_wrap_findings(text), [])

    def test_each_paragraph_is_reported(self):
        self.assertEqual(
            [line for line, excerpt in self.check_writing.hard_wrap_findings(WRAPPED + "\n\n" + WRAPPED)],
            [1, 5],
        )

    def test_yaml_is_clean(self):
        for suffix in (".yaml", ".yml"):
            with self.subTest(suffix=suffix):
                path = self.base / ("draft" + suffix)
                path.write_text(WRAPPED, encoding="utf-8")
                self.assertEqual(self.check_writing.inspect_file(path, {"hard-wrap"}), [])

    def test_hard_wrap_is_opt_in(self):
        path = self.base / "draft.md"
        path.write_text(WRAPPED, encoding="utf-8")
        self.assertEqual(self.check_writing.parse_args([str(path)]).rules, self.check_writing.DEFAULT_RULES)
        self.assertNotIn("hard-wrap", self.check_writing.DEFAULT_RULES)
        self.assertEqual(self.check_writing.inspect_file(path, self.check_writing.DEFAULT_RULES), [])
        self.assertEqual(self.check_writing.inspect_file(path, self.check_writing.RULES), [(1, "hard-wrap", WRAPPED.splitlines()[0])])

    def test_unavailable_hard_wrap_reports_configuration_error(self):
        output = io.StringIO()
        with mock.patch.object(self.check_writing, "hard_wrap_findings", None):
            with contextlib.redirect_stderr(output):
                result = self.check_writing.main(["--rules", "hard-wrap", str(self.base)])
        self.assertEqual(result, 2)
        self.assertEqual(output.getvalue(), "check-writing: hard-wrap rule needs claude/hooks/_common.py next to this checker\n")

    def test_inspect_file_rejects_unavailable_helper(self):
        with mock.patch.object(self.check_writing, "hard_wrap_findings", None):
            with self.assertRaisesRegex(RuntimeError, "hard-wrap rule needs claude/hooks/_common.py"):
                self.check_writing.inspect_file(self.base / "draft.md", {"hard-wrap"})

    def test_main_converts_runtime_error_to_exit_two(self):
        path = self.base / "draft.md"
        path.write_text("Clean.", encoding="utf-8")
        output = io.StringIO()
        with mock.patch.object(self.check_writing, "inspect_file", side_effect=RuntimeError(self.check_writing.HARD_WRAP_UNAVAILABLE)):
            with contextlib.redirect_stderr(output):
                result = self.check_writing.main(["--rules", "hard-wrap", str(path)])
        self.assertEqual(result, 2)
        self.assertEqual(output.getvalue(), self.check_writing.HARD_WRAP_UNAVAILABLE + "\n")

    def test_broken_helper_import_is_caught(self):
        for source in (b"invalid syntax here", b"\xff"):
            with self.subTest(source=source):
                checker = self.base / "tools" / "check_writing.py"
                checker.parent.mkdir(exist_ok=True)
                shutil.copy2(self.check_writing.__file__, checker)
                hooks = self.base / "claude" / "hooks"
                hooks.mkdir(parents=True, exist_ok=True)
                (hooks / "_common.py").write_bytes(source)
                path = self.base / "draft.md"
                path.write_text("Clean.", encoding="utf-8")
                for arguments, expected in (([], 0), (["--rules", "hard-wrap"], 2)):
                    result = subprocess.run(
                        [sys.executable, "-I", str(checker)] + arguments + [str(path)],
                        cwd=self.base, capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)

    def test_list_context_ends_at_heading_fence_or_prose(self):
        for separator in ("## Heading", "```\n```", "A separate paragraph."):
            with self.subTest(separator=separator):
                text = "- Bullet\n" + separator + "\n"
                text += "\n".join("  " + line for line in WRAPPED.splitlines())
                expected_line = 3 + separator.count("\n")
                self.assertEqual(self.check_writing.hard_wrap_findings(text), [(expected_line, WRAPPED.splitlines()[0])])

    def test_defaults_work_without_hard_wrap_helper(self):
        path = self.base / "draft.md"
        path.write_text(WRAPPED, encoding="utf-8")
        output = io.StringIO()
        with mock.patch.object(self.check_writing, "hard_wrap_findings", None):
            with contextlib.redirect_stdout(output):
                result = self.check_writing.main([str(path)])
        self.assertEqual(result, 0)
        self.assertEqual(output.getvalue(), "0 findings in 1 files\n")

    def test_standalone_checker(self):
        checker = self.base / "check_writing.py"
        shutil.copy2(self.check_writing.__file__, checker)
        path = self.base / "draft.md"
        path.write_text(WRAPPED, encoding="utf-8")
        for arguments, expected in (([], 0), (["--rules", "hard-wrap"], 2)):
            with self.subTest(arguments=arguments):
                result = subprocess.run(
                    [sys.executable, "-I", str(checker)] + arguments + [str(path)],
                    cwd=self.base, capture_output=True, text=True, check=False,
                )
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                if expected == 2:
                    self.assertIn("hard-wrap rule needs claude/hooks/_common.py", result.stderr)

    def test_front_matter_with_blank_line_and_folded_description(self):
        text = "-" * 3 + "\ntitle: Draft\n\ndescription: >\n"
        text += "\n".join("  " + line for line in WRAPPED.splitlines())
        text += "\n# Comment\ntags:\n- draft\n" + "-" * 3
        self.assertEqual(self.check_writing.hard_wrap_findings(text), [])

    def test_prose_between_thematic_breaks_is_reported(self):
        text = "-" * 3 + "\n" + WRAPPED + "\n" + "-" * 3
        self.assertEqual(self.check_writing.hard_wrap_findings(text), [(2, WRAPPED.splitlines()[0])])

    def test_front_matter_closing_marker_has_line_limit(self):
        for closing_line, expected in ((400, []), (401, [(2, "title: " + "A" * 30)])):
            with self.subTest(closing_line=closing_line):
                text = "-" * 3 + "\ntitle: " + "A" * 30 + "\nother: value\n"
                text += "\n" * (closing_line - 4) + "-" * 3
                self.assertEqual(self.check_writing.hard_wrap_findings(text), expected)

    def test_front_matter_beyond_old_line_limit_is_clean(self):
        for closing_line in (60, 61, 80, 136):
            with self.subTest(closing_line=closing_line):
                text = "-" * 3 + "\ntitle: " + "A" * 30 + "\nother: value\n"
                text += "\n" * (closing_line - 4) + "-" * 3
                self.assertEqual(self.check_writing.hard_wrap_findings(text), [])
                self.assertEqual(
                    self.check_writing.hard_wrap_findings(text + "\n" + WRAPPED),
                    [(closing_line + 1, WRAPPED.splitlines()[0])],
                )

    def test_two_line_paragraph_is_reported(self):
        text = "intro\n\n" + "\n".join(WRAPPED.splitlines()[:2])
        self.assertEqual(self.check_writing.hard_wrap_findings(text), [(3, WRAPPED.splitlines()[0])])

    def test_first_wrap_pair_is_reported(self):
        text = "intro\n\n" + WRAPPED.splitlines()[0] + "\nand a short line\n"
        text += WRAPPED.splitlines()[1] + "\nand a final short line"
        self.assertEqual(self.check_writing.hard_wrap_findings(text), [(3, WRAPPED.splitlines()[0])])

    def run_checker(self, text):
        path = self.base / "draft.txt"
        path.write_text(text, encoding="utf-8")
        return path, subprocess.run(
            [sys.executable, str(Path(self.check_writing.__file__)), "--rules", "hard-wrap", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=scaled(5), check=False,
        )

    def test_cli_reports_one_finding(self):
        path, result = self.run_checker(WRAPPED)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            f"{path}:1: hard-wrap: {WRAPPED.splitlines()[0]}",
            "1 findings in 1 files",
        ])

    def test_cli_clean_file(self):
        path, result = self.run_checker("A single line paragraph.")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "0 findings in 1 files\n")


def read_json_test(path):
    with Path(path).open("r", encoding="utf-8-sig") as handle:
        return json.load(handle)


if __name__ == "__main__":
    unittest.main(verbosity=2)
