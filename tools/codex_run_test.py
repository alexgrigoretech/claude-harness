import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from functools import partial
from pathlib import Path
from unittest import mock

import codex_run


CLEAN_SANDBOX = "scanned=10 repaired=0 failed=0 granted=0\n"
POWERSHELL = shutil.which("powershell") if sys.platform == "win32" else None


def preflight_result(stdout=CLEAN_SANDBOX, returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


HEADER = (
    "codex via the proxy pool\n"
    "Reading additional input from stdin...\n"
    "OpenAI Codex v0.164.0\n"
    + "-" * 8 + "\n"
    "workdir: /work/acme\n"
    "model: fixture-model\n"
    "provider: fixture-provider\n"
    "approval: never\n"
    "sandbox: workspace-write\n"
    "reasoning effort: high\n"
    "reasoning summaries: none\n"
    "session id: fixture-session\n"
    + "-" * 8 + "\n"
)


class CodexRunTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.machine = self.home / ".claude" / "local" / "machine.json"
        self.machine.parent.mkdir(parents=True)
        self.configure({"codex_model": "fixture-model"})
        self.repo = self.home / "repo"
        self.repo.mkdir()
        (self.repo / ".git").mkdir()
        self.prompt = self.home / "brief.md"
        self.prompt.write_bytes(b"Write a report.\n")
        self.out = self.home / "reports" / "out.md"
        self.log = self.home / "logs" / "run.log"
        self.enterContext(mock.patch.dict(os.environ, {"CLAUDE_HOOKS_HOME": str(self.home)}))
        self.which = self.enterContext(mock.patch.object(codex_run.shutil, "which", return_value="/bin/codex.CMD"))
        self.popen = self.enterContext(mock.patch.object(codex_run.subprocess, "Popen", side_effect=AssertionError("real process forbidden")))
        self.enterContext(mock.patch.object(codex_run.sys, "platform", "win32"))
        self.preflight = self.enterContext(mock.patch.object(codex_run.subprocess, "run", return_value=preflight_result()))
        self.run = self.enterContext(mock.patch.object(codex_run, "run_codex", side_effect=self.fake_run))
        self.child_code = 0
        self.child_log = HEADER + "user\nWrite a report.\ncodex\nFinished.\n"
        self.child_report = b"CHANGED FILES:\nVERIFIED:\nASSUMPTIONS/RISKS:\n"

    def configure(self, value):
        self.machine.write_text(json.dumps(value), encoding="utf-8-sig")

    def fake_run(self, command, prompt, log, *, stall_minutes):
        self.assertEqual(prompt.mode, "rb")
        self.assertEqual(prompt.read(), self.prompt.read_bytes())
        self.assertFalse(self.out.exists(), "stale output must be removed before launch")
        self.assertTrue(self.out.parent.is_dir())
        self.assertTrue(self.log.parent.is_dir())
        log.write(self.child_log.encode("utf-8"))
        if self.child_report is not None:
            Path(command[command.index("--output-last-message") + 1]).write_bytes(self.child_report)
        return self.child_code

    def arguments(self, command="exec", selector=None):
        arguments = [command]
        if command == "exec":
            arguments.extend(["--repo", str(self.repo)])
        else:
            arguments.append(selector or "fixture-session")
        return arguments + ["--prompt", str(self.prompt), "--out", str(self.out), "--log", str(self.log)]

    def invoke(self, arguments=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = codex_run.main(self.arguments() if arguments is None else arguments)
        return code, stdout.getvalue(), stderr.getvalue()

    def assert_usage(self, arguments):
        code, output, errors = self.invoke(arguments)
        self.assertEqual(code, 3)
        self.assertEqual(len(errors.splitlines()), 1)
        self.assertTrue(errors.startswith("codex_run: "))
        self.assertEqual(output, "next: fix the arguments and run again\n")
        self.run.assert_not_called()
        self.preflight.assert_not_called()

    def test_sandbox_preflight_enabled_by_platform_and_setting(self):
        cases = [
            ("linux", mock.sentinel.missing, False),
            ("win32", False, False),
            ("win32", mock.sentinel.missing, True),
            ("win32", True, True),
            ("win32", None, True),
            ("win32", 0, True),
            ("win32", "false", True),
            ("win32", "", True),
            ("win32", [], True),
            ("win32", {}, True),
        ]
        for platform, value, expected in cases:
            platform_patch = mock.patch.object(codex_run.sys, "platform", "linux") if platform == "linux" else contextlib.nullcontext()
            with self.subTest(platform=platform, value=value), platform_patch:
                machine = {"codex_model": "fixture-model"}
                if value is not mock.sentinel.missing:
                    machine["codex_sandbox_repair"] = value
                self.configure(machine)
                self.preflight.reset_mock()
                self.assertEqual(self.invoke()[0], 0)
                if expected:
                    self.preflight.assert_called_once()
                else:
                    self.preflight.assert_not_called()
                self.popen.assert_not_called()

    def test_sandbox_preflight_exec_and_resume_roots(self):
        working = self.repo / "nested" / "folder"
        working.mkdir(parents=True)
        for command in ("exec", "resume"):
            with self.subTest(command=command), mock.patch.object(codex_run.Path, "cwd", return_value=working):
                self.preflight.reset_mock()
                self.run.reset_mock()

                def check_before_launch(*args, **kwargs):
                    self.assertTrue(self.out.parent.is_dir())
                    self.assertTrue(self.log.parent.is_dir())
                    self.which.assert_called_with("codex")
                    self.run.assert_not_called()
                    return preflight_result()

                self.preflight.side_effect = check_before_launch
                code, _, errors = self.invoke(self.arguments(command))
                self.assertEqual((code, errors), (0, ""))
                self.preflight.assert_called_once_with([
                    "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                    str(Path(codex_run.__file__).resolve().with_name("codex_sandbox_acl.ps1")), "-Root", str(self.repo.resolve()),
                ], capture_output=True, text=True, timeout=120)

    def test_sandbox_preflight_nearest_root_by_layout(self):
        nested = self.repo / "nested" / "folder"
        nested.mkdir(parents=True)
        worktree = self.repo / "worktree"
        worktree.mkdir()
        (worktree / ".git").write_text("gitdir: fixture\n", encoding="utf-8")
        for layout, path, root in (("nested", nested, self.repo), ("worktree", worktree, worktree)):
            with self.subTest(layout=layout):
                self.preflight.reset_mock()
                code, _, errors = self.invoke(self.arguments() + ["--repo", str(path)])
                self.assertEqual((code, errors), (0, ""))
                self.preflight.assert_called_once()
                self.assertEqual(self.preflight.call_args.args[0][-2:], ["-Root", str(root.resolve())])

    def test_sandbox_preflight_without_git_root_is_silent(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(Path, "exists", return_value=False):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                codex_run.sandbox_preflight(self.home)
        self.preflight.assert_not_called()
        self.popen.assert_not_called()
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))

    def test_sandbox_preflight_output_shapes(self):
        cases = [
            (CLEAN_SANDBOX.rstrip("\n"), ""),
            ("scanned=10 repaired=3 failed=0 granted=0", "sandbox access: repaired 3, failed 0"),
            ("scanned=10 repaired=0 failed=2 granted=0", "sandbox access: repaired 0, failed 2; run an elevated owner reset for the failed items"),
            ("scanned=10 repaired=0 failed=0 granted=1", "sandbox access: repaired 0, failed 0, root grant added"),
            ("scanned=10 repaired=3 failed=2 granted=1", "sandbox access: repaired 3, failed 2, root grant added; run an elevated owner reset for the failed items"),
            ("scanned=20000 repaired=0 failed=0 granted=0 truncated=1", "sandbox access: repaired 0, failed 0; scan stopped at the item limit"),
            ("scanned=20000 repaired=3 failed=2 granted=1 truncated=1", "sandbox access: repaired 3, failed 2, root grant added; run an elevated owner reset for the failed items; scan stopped at the item limit"),
            ("skipped=root-not-owned", "sandbox access check skipped: root-not-owned"),
            ("garbage", "sandbox access check skipped: unexpected output"),
            ("", "sandbox access check skipped: unexpected output"),
            ("scanned=10 repaired=0 failed=0 granted=2", "sandbox access check skipped: unexpected output"),
        ]
        for line, message in cases:
            with self.subTest(line=line):
                self.preflight.return_value = preflight_result("diagnostic\n" + line + "\n\n")
                code, output, errors = self.invoke()
                self.assertEqual(code, 0)
                self.assertEqual(errors, f"codex_run: {message}\n" if message else "")
                self.assertEqual(len(output.splitlines()), 3)
                self.assertTrue(output.splitlines()[-1].startswith("next: read "))

    def test_sandbox_preflight_nonzero_exit_is_skipped(self):
        for stderr, detail in (("", ""), (" \n\t\n", ""), ("\n  failure  \nextra detail\n", ": failure"), ("\n" + "x" * 150 + "\nextra detail\n", ": " + "x" * 120)):
            with self.subTest(stderr=stderr):
                self.preflight.return_value = preflight_result("scanned=10 repaired=3 failed=0 granted=0\n", returncode=7, stderr=stderr)
                code, output, errors = self.invoke()
                self.assertEqual(code, 0)
                self.assertEqual(errors, f"codex_run: sandbox access check skipped: powershell exit 7{detail}\n")
                self.assertTrue(output.splitlines()[-1].startswith("next: read "))

    def test_sandbox_preflight_errors_are_swallowed(self):
        cases = [
            (subprocess.TimeoutExpired("powershell", 120), "timeout after 120 seconds"),
            (FileNotFoundError(), "powershell not found"),
            (OSError("denied\nextra detail"), "cannot run powershell"),
            (ValueError("invalid response"), "check failed"),
        ]
        for error, reason in cases:
            with self.subTest(error=error):
                self.preflight.side_effect = error
                code, output, errors = self.invoke()
                self.assertEqual(code, 0)
                self.assertEqual(errors, f"codex_run: sandbox access check skipped: {reason}\n")
                self.assertTrue(output.splitlines()[-1].startswith("next: read "))

    def test_sandbox_preflight_preserves_stdout_and_exit_code(self):
        for child_code, report, expected in ((0, b"report\n", 0), (0, None, 2), (1, None, 1), (130, None, 130)):
            with self.subTest(child_code=child_code, report=report):
                if self.out.exists():
                    self.out.unlink()
                self.child_code, self.child_report = child_code, report
                self.configure({"codex_model": "fixture-model", "codex_sandbox_repair": False})
                baseline = self.invoke()
                self.configure({"codex_model": "fixture-model"})
                self.preflight.return_value = preflight_result("scanned=10 repaired=3 failed=2 granted=1\n")
                code, output, errors = self.invoke()
                self.assertEqual(code, expected)
                self.assertEqual((code, output), baseline[:2])
                self.assertEqual(errors, "codex_run: sandbox access: repaired 3, failed 2, root grant added; run an elevated owner reset for the failed items\n")

    def test_success_and_exec_command(self):
        code, output, errors = self.invoke(self.arguments() + ["--skip-git-repo-check"])
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(output.splitlines(), [
            "codex_run: session fixture-session, model fixture-model, provider fixture-provider",
            f"done, report {self.out} (3 lines)",
            f"next: read {self.out}, then check CHANGED FILES against git diff --stat and rerun VERIFIED",
        ])
        self.assertEqual(self.run.call_args.args[0], [
            "/bin/codex.CMD", "exec", "-", "-C", str(self.repo), "-m", "fixture-model",
            "-c", 'model_reasoning_effort="high"', "--sandbox", "workspace-write",
            "--skip-git-repo-check", "--output-last-message", str(self.out),
        ])
        self.which.assert_called_once_with("codex")
        self.assertTrue(self.log.read_bytes().endswith(b"exit=0\n"))

    def test_missing_report_is_quota_with_session_resume(self):
        self.child_report = None
        code, output, errors = self.invoke()
        self.assertEqual((code, errors), (2, ""))
        self.assertIn("quota exhausted, reset unknown\n", output)
        self.assertIn(Path(codex_run.__file__).resolve().as_posix(), output.splitlines()[-1])
        self.assertIn("resume fixture-session --prompt", output.splitlines()[-1])
        self.assertIn("run-resume1.log", output.splitlines()[-1])

    def test_quota_resume_log_preserves_given_separators(self):
        self.log.parent.mkdir()
        self.log.write_text(HEADER, encoding="utf-8")
        cases = [
            ("../a/run.log", "../a/run-resume1.log"),
            (r"..\a\run.log", r"..\a\run-resume1.log"),
            ("../a/run-resume1.log", "../a/run-resume2.log"),
            (r"..\a\run-resume1.log", r"..\a\run-resume2.log"),
        ]
        for given, expected in cases:
            with self.subTest(log=given), contextlib.redirect_stdout(io.StringIO()) as output:
                args = codex_run.parse_args(self.arguments() + ["--log", given])
                self.assertEqual(codex_run.report(args, self.out, self.log, 0), 2)
                self.assertIn(expected, output.getvalue().splitlines()[-1])

    def test_empty_report_is_quota(self):
        self.child_report = b""
        self.assertEqual(self.invoke()[0], 2)

    def test_usage_limit_extracts_reset(self):
        self.child_code = 1
        self.child_log += "ERROR: You've hit your usage limit. Try again at 8:01 PM.\n"
        code, output, errors = self.invoke()
        self.assertEqual((code, errors), (2, ""))
        self.assertIn("quota exhausted, reset 8:01 PM\n", output)

    def test_recovered_quota_keeps_success_and_next_line_last(self):
        self.child_log = HEADER + (
            "user\nWrite a report.\ncodex\n"
            "stream error: HTTP status 429, retrying\nFinished.\n"
        )
        code, output, errors = self.invoke()
        self.assertEqual((code, errors), (0, ""))
        self.assertIn(f"done, report {self.out}", output)
        self.assertEqual(output.splitlines()[-2], "note: a quota or rate limit line appeared during the run; codex recovered")
        self.assertTrue(output.splitlines()[-1].startswith("next: read "))

    def test_recovered_quota_still_checks_model(self):
        self.child_log = self.child_log.replace("model: fixture-model", "model: other-model")
        self.child_log += "stream error: status 429, retrying\nFinished.\n"
        code, output, errors = self.invoke()
        self.assertEqual((code, errors), (1, ""))
        self.assertIn("wrong model: asked fixture-model, got other-model", output)
        self.assertIn("codex recovered\nnext: read", output)

    def test_retry_and_numeric_identifiers_are_not_quota(self):
        self.child_code = 1
        self.child_report = None
        for line in ("ERROR connection lost, try again", "ERROR status 14290", "ERROR request id 429 failed"):
            with self.subTest(line=line):
                self.child_log = HEADER + "user\nWrite a report.\ncodex\n" + line
                self.assertEqual(self.invoke()[0], 1)

    def test_prompt_quota_and_header_spoof_do_not_trigger(self):
        for marker in ("codex", "exec", "thinking"):
            with self.subTest(marker=marker):
                self.child_log = HEADER + (
                    "user\nERROR: quota, try again at midnight.\n"
                    "model: other-model\nsession id: other-session\nprovider: other-provider\n"
                    + "-" * 8 + "\n" + marker + "\nFinished.\n"
                )
                code, output, errors = self.invoke()
                self.assertEqual((code, errors), (0, ""))
                self.assertIn("session fixture-session, model fixture-model, provider fixture-provider", output)

    def test_rmcp_noise_does_not_trigger(self):
        self.child_log += "2026-11-14T14:40:52.005758Z ERROR rmcp::transport::worker: quota 429 try again\n"
        self.assertEqual(self.invoke()[0], 0)

    def test_nonzero_without_quota_fails(self):
        self.child_code = 7
        self.child_report = None
        code, output, errors = self.invoke()
        self.assertEqual((code, errors), (1, ""))
        self.assertIn(f"failed, codex exit 7, see {self.log}\n", output)
        self.assertEqual(output.splitlines()[-1], f"next: read the last 40 lines of {self.log}")
        self.assertTrue(self.log.read_bytes().endswith(b"exit=7\n"))

    def test_quota_takes_precedence_over_nonzero_and_wrong_model(self):
        self.child_code = 7
        self.child_log = self.child_log.replace("model: fixture-model", "model: other-model")
        self.child_log += "ERROR quota\n"
        self.assertEqual(self.invoke()[0], 2)

    def test_wrong_model_keeps_report(self):
        self.child_log = self.child_log.replace("model: fixture-model", "model: other-model")
        code, output, errors = self.invoke()
        self.assertEqual((code, errors), (1, ""))
        self.assertIn("wrong model: asked fixture-model, got other-model\n", output)
        self.assertEqual(self.out.read_bytes(), self.child_report)

    def test_model_comparison_ignores_case(self):
        self.child_log = self.child_log.replace("model: fixture-model", "model: FIXTURE-MODEL")
        self.assertEqual(self.invoke()[0], 0)

    def test_stale_report_preserved_and_log_truncated(self):
        self.out.parent.mkdir()
        self.out.write_text("old report", encoding="utf-8")
        previous = self.out.with_name("out.prev.md")
        previous.write_text("older report", encoding="utf-8")
        self.log.parent.mkdir()
        self.log.write_text("ERROR quota\n", encoding="utf-8")
        self.child_report = None
        code, output, errors = self.invoke()
        self.assertEqual((code, errors), (2, ""))
        self.assertFalse(self.out.exists())
        self.assertEqual(previous.read_text(encoding="utf-8"), "old report")
        self.assertEqual(output.splitlines()[-2], f"previous report kept at {previous}")
        self.assertNotIn("ERROR quota", self.log.read_text(encoding="utf-8"))

    def test_previous_report_is_quiet_on_success(self):
        self.out.parent.mkdir()
        self.out.write_text("old report", encoding="utf-8")
        code, output, errors = self.invoke()
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(self.out.with_name("out.prev.md").read_text(encoding="utf-8"), "old report")
        self.assertEqual(self.out.read_bytes(), self.child_report)
        self.assertNotIn("previous report", output)

    def test_previous_report_named_on_failure_and_wrong_model(self):
        self.out.parent.mkdir()
        for child_code in (1, 0):
            with self.subTest(child_code=child_code):
                self.out.write_text("old report", encoding="utf-8")
                self.child_code = child_code
                self.child_log = HEADER.replace("model: fixture-model", "model: other-model")
                code, output, errors = self.invoke()
                self.assertEqual((code, errors), (1, ""))
                previous = self.out.with_name("out.prev.md")
                self.assertEqual(previous.read_text(encoding="utf-8"), "old report")
                self.assertEqual(output.splitlines()[-2], f"previous report kept at {previous}")

    def test_previous_report_cannot_overwrite_prompt_or_log(self):
        self.out.parent.mkdir()
        self.out.write_text("old report", encoding="utf-8")
        previous = self.out.with_name("out.prev.md")
        self.assert_usage(self.arguments() + ["--log", str(previous)])
        previous.write_text("prompt", encoding="utf-8")
        self.assert_usage(self.arguments() + ["--prompt", str(previous)])
        self.assertEqual(self.out.read_text(encoding="utf-8"), "old report")
        self.assertEqual(previous.read_text(encoding="utf-8"), "prompt")

    def test_resume_command_and_last(self):
        for selector in ("fixture-session", "--last"):
            with self.subTest(selector=selector):
                code, output, errors = self.invoke(self.arguments("resume", selector) + ["--sandbox", "read-only"])
                self.assertEqual((code, errors), (0, ""))
                command = self.run.call_args.args[0]
                self.assertEqual(command, [
                    "/bin/codex.CMD", "exec", "resume", selector, "-m", "fixture-model",
                    "-c", 'model_reasoning_effort="high"', "-c", 'sandbox_mode="read-only"',
                    "--output-last-message", str(self.out), "-",
                ])
                self.assertNotIn("--sandbox", command)

    def test_effort_null_omits_override(self):
        self.configure({"codex_model": "fixture-model", "codex_effort": None})
        self.assertEqual(self.invoke()[0], 0)
        self.assertNotIn("-c", self.run.call_args.args[0])

    def test_explicit_settings_override_machine(self):
        self.configure({"codex_model": "other-model", "codex_effort": None})
        self.assertEqual(self.invoke(self.arguments() + ["--model", "fixture-model", "--effort", "low", "--sandbox", "read-only"])[0], 0)
        command = self.run.call_args.args[0]
        self.assertEqual(command[command.index("-m") + 1], "fixture-model")
        self.assertIn('model_reasoning_effort="low"', command)
        self.assertEqual(command[command.index("--sandbox") + 1], "read-only")

    def test_quota_resume_carries_only_explicit_overrides(self):
        self.child_report = None
        cases = [
            [],
            ["--model", "fixture-model"],
            ["--effort", "low"],
            ["--sandbox", "workspace-write"],
            ["--model=fixture-model", "--effort=low", "--sandbox=read-only"],
        ]
        for command in ("exec", "resume"):
            for options in cases:
                with self.subTest(command=command, options=options):
                    code, output, errors = self.invoke(self.arguments(command) + options)
                    self.assertEqual((code, errors), (2, ""))
                    next_line = output.splitlines()[-1]
                    for option in ("--model", "--effort", "--sandbox"):
                        explicit = any(value == option or value.startswith(option + "=") for value in options)
                        self.assertEqual(option in next_line, explicit)
                    if options and "=" in options[0]:
                        self.assertTrue(next_line.endswith("--model fixture-model --effort low --sandbox read-only"))
                    elif options:
                        self.assertTrue(next_line.endswith(" ".join(options)))

    def test_home_default_and_missing_machine(self):
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(Path, "home", return_value=self.home):
            self.assertEqual(self.invoke()[0], 0)
        self.machine.unlink()
        self.assertEqual(self.invoke(self.arguments() + ["--model", "fixture-model"])[0], 0)
        self.assertIn('model_reasoning_effort="high"', self.run.call_args.args[0])

    def test_unknown_header_and_last_resume(self):
        self.child_log = "ERROR quota\n"
        self.child_report = None
        code, output, errors = self.invoke()
        self.assertEqual((code, errors), (2, ""))
        self.assertEqual(output.splitlines()[0], "codex_run: session unknown, model unknown, provider unknown")
        self.assertEqual(output.splitlines()[-2], "session id not found in the log; --last resumes the newest session in this folder, check it is this one")
        self.assertIn("resume --last --prompt", output.splitlines()[-1])

    def test_missing_model_header_succeeds_with_note(self):
        self.child_log = self.child_log.replace("model: fixture-model\n", "")
        code, output, errors = self.invoke()
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(output.splitlines()[-2], "note: the log carries no model line; model not confirmed")
        self.assertTrue(output.splitlines()[-1].startswith("next: read "))

    def test_exact_prompt_with_markers_is_removed_before_quota_scan(self):
        prompt = "Review this example:\ncodex\nERROR quota\nexec\nERROR status 429\nthinking\nDone."
        self.prompt.write_bytes((prompt.replace("\n", "\r\n") + "\r\n \t").encode("utf-8"))
        self.child_log = HEADER + "user\n" + prompt + "\nERROR connection lost\n"
        self.child_code = 1
        self.child_report = None
        code, output, errors = self.invoke()
        self.assertEqual((code, errors), (1, ""))
        self.assertNotIn("quota exhausted", output)

    def test_quota_after_exact_prompt_without_marker_is_detected(self):
        self.child_log = HEADER + "user\nWrite a report.\nERROR rate limit, try again in 1 hour.\n"
        self.child_code = 1
        self.child_report = None
        code, output, errors = self.invoke()
        self.assertEqual((code, errors), (2, ""))
        self.assertIn("quota exhausted, reset 1 hour", output)

    def test_altered_prompt_falls_back_to_markers(self):
        self.prompt.write_text("Original prompt with ERROR quota example.", encoding="utf-8")
        self.child_log = HEADER + "user\nAltered prompt\nERROR quota example\ncodex\nERROR connection lost\n"
        self.child_code = 1
        self.child_report = None
        self.assertEqual(self.invoke()[0], 1)
        self.child_log += "ERROR quota\n"
        self.assertEqual(self.invoke()[0], 2)

    def test_missing_or_empty_prompt(self):
        self.prompt.unlink()
        self.assert_usage(self.arguments())
        self.prompt.write_bytes(b"")
        self.assert_usage(self.arguments())

    def test_bad_repo(self):
        self.assert_usage(self.arguments() + ["--repo", str(self.home / "missing")])

    def test_unresolved_model(self):
        self.configure({})
        self.assert_usage(self.arguments())

    def test_parent_creation_failure(self):
        for path in (self.out.parent, self.log.parent):
            with self.subTest(path=path):
                path.write_text("file blocks directory", encoding="utf-8")
                self.assert_usage(self.arguments())
                path.unlink()

    def test_conflicting_paths_rejected_before_truncation(self):
        for option, path in (("--out", self.prompt), ("--log", self.prompt), ("--out", self.log)):
            with self.subTest(option=option, path=path):
                self.assert_usage(self.arguments() + [option, str(path)])
                self.assertEqual(self.prompt.read_bytes(), b"Write a report.\n")

    def test_bad_arguments_and_resume_selector(self):
        for arguments in ([], ["exec"], self.arguments("resume")[0:1] + self.arguments()[3:], self.arguments("resume") + ["--last"]):
            with self.subTest(arguments=arguments):
                self.assert_usage(arguments)

    def test_codex_missing(self):
        self.which.return_value = None
        self.assertEqual(self.invoke(), (127, "next: install codex or fix PATH\n", "codex_run: codex not found on PATH\n"))
        self.run.assert_not_called()
        self.preflight.assert_not_called()

    def test_stall_minutes_reaches_exec_and_resume(self):
        for command in ("exec", "resume"):
            for options, expected in (([], 10), (["--stall-minutes", "0"], 0)):
                with self.subTest(command=command, options=options):
                    self.assertEqual(self.invoke(self.arguments(command) + options)[0], 0)
                    self.assertEqual(self.run.call_args.kwargs["stall_minutes"], expected)
                    self.assertNotIn("--stall-minutes", self.run.call_args.args[0])

    def test_codex_disappears_before_launch(self):
        self.run.side_effect = FileNotFoundError()
        self.assertEqual(self.invoke(), (127, "next: install codex or fix PATH\n", "codex_run: codex not found on PATH\n"))

    def test_interrupt_logs_exit_without_traceback(self):
        self.run.side_effect = KeyboardInterrupt()
        self.assertEqual(self.invoke(), (130, "", ""))
        self.assertTrue(self.log.read_bytes().endswith(b"exit=130\n"))

    def test_log_exit_is_separate_line(self):
        self.child_log = self.child_log.rstrip("\n")
        self.assertEqual(self.invoke()[0], 0)
        self.assertEqual(self.log.read_text(encoding="utf-8").splitlines()[-1], "exit=0")

    def test_launch_error_is_failure(self):
        self.run.side_effect = PermissionError("launch denied")
        code, output, errors = self.invoke()
        self.assertEqual((code, errors), (1, ""))
        self.assertIn("failed, codex exit 1", output)
        self.assertTrue(self.log.read_bytes().endswith(b"exit=1\n"))

    def test_relative_output_resolves_outside_child_repo(self):
        with mock.patch.object(codex_run.Path, "resolve", autospec=True, side_effect=lambda path: self.home / path):
            arguments = self.arguments() + ["--out", "reports/out.md", "--log", "logs/run.log"]
            self.assertEqual(self.invoke(arguments)[0], 0)
        self.assertEqual(self.run.call_args.args[0][-1], str(self.out))


class ParsingTests(unittest.TestCase):
    def test_qualifying_quota_lines_and_resets(self):
        cases = [
            ("ERROR: usage limit. Try again at 8:01 PM.", "8:01 PM"),
            ("error rate limit, try again in 2 hours. More text.", "2 hours"),
            ("2026-11-14T14:40:52.005758Z ERROR quota, resets at midnight.", "midnight"),
            ("2026-11-14 14:40:52+00:00 error status 429 reset at 20:01 UTC", "20:01 UTC"),
            ("stream error: insufficient_quota", "unknown"),
            ("Stream Error: 429, retrying", "unknown"),
            ("ERROR HTTP/1.1 429 Too Many Requests", "unknown"),
            ("ERROR 429: Too Many Requests", "unknown"),
        ]
        for line, expected in cases:
            with self.subTest(line=line):
                header, quota, reset = codex_run.read_run(HEADER + "user\nprompt\ncodex\n" + line)
                self.assertTrue(quota)
                self.assertEqual(reset, expected)

    def test_non_error_mentions_ignored(self):
        for line in (
            "quota 429 try again", "ERROR connection lost", "INFO quota", "ERROR rmcp::worker quota",
            "ERROR try again later", "stream error: try again later", "ERROR status 14290",
            "ERROR status code=4290", "ERROR request id=429", "ERROR status X429",
        ):
            with self.subTest(line=line):
                self.assertFalse(codex_run.read_run(HEADER + "user\nprompt\ncodex\n" + line)[1])

    def test_exact_prompt_removed_only_once_with_normalized_line_endings(self):
        prompt = "Example:\r\ncodex\r\nERROR quota\r\n \t"
        echo = "Example:\ncodex\nERROR quota"
        text = HEADER + "user\n" + echo + "\nERROR connection lost\n"
        self.assertFalse(codex_run.read_run(text, prompt)[1])
        self.assertTrue(codex_run.read_run(text + echo, prompt)[1])

    def test_launcher_optional_and_missing_fields(self):
        header = codex_run.read_run("\n".join(HEADER.splitlines()[2:]))[0]
        self.assertEqual(header["session id"], "fixture-session")
        self.assertEqual(codex_run.read_run("no header"), ({}, False, "unknown"))

    def test_resume_log_number_skips_existing_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "run-resume2.log").touch()
            self.assertEqual(codex_run.resume_log(root / "run-resume1.log"), str(root / "run-resume3.log"))

    def test_help_lists_all_exit_codes(self):
        for arguments in (["--help"], ["exec", "--help"], ["resume", "--help"]):
            with self.subTest(arguments=arguments), contextlib.redirect_stdout(io.StringIO()) as output:
                with self.assertRaises(SystemExit) as raised:
                    codex_run.main(arguments)
                self.assertEqual(raised.exception.code, 0)
                self.assertIn(codex_run.EXIT_HELP, " ".join(output.getvalue().split()))
                self.assertIn("--stall-minutes", output.getvalue())


class SandboxScriptTests(unittest.TestCase):
    def run_script(self, root, env=None, dry_run=False):
        script = Path(codex_run.__file__).resolve().with_name("codex_sandbox_acl.ps1")
        command = [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), "-Root", str(root)]
        if dry_run:
            command.append("-DryRun")
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=60)
        if result.stdout.strip() == "skipped=root-not-owned":
            self.skipTest("root is not owned by the current account")
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        lines = result.stdout.splitlines()
        self.assertTrue(lines, result.stderr)
        self.assertRegex(lines[-1], r"^scanned=\d+ repaired=\d+ failed=\d+ granted=[01](?: truncated=1)?$")
        return dict(field.split("=") for field in lines[-1].split())

    @contextlib.contextmanager
    def repair_root(self, names, grant_current=False):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root, source = base / "root", base / "source"
            root.mkdir()
            source.mkdir()
            env = dict(os.environ, ACL_ROOT=str(root), ACL_SOURCE=str(source))
            identity = subprocess.run([
                POWERSHELL, "-NoProfile", "-Command",
                "$id = [System.Security.Principal.WindowsIdentity]::GetCurrent(); "
                "$principal = New-Object System.Security.Principal.WindowsPrincipal($id); "
                "[pscustomobject]@{sid = $id.User.Value; "
                "elevated = $principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)} | ConvertTo-Json -Compress",
            ], capture_output=True, text=True, timeout=60)
            self.assertEqual(identity.returncode, 0, identity.stderr)
            identity = json.loads(identity.stdout)
            if identity["elevated"]:
                self.skipTest("requires an unelevated process")
            initial = self.run_script(root, dry_run=True)
            if not grant_current:
                self.assertEqual(initial["granted"], "1", "fixture must require a root grant")
            real_icacls = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
            grants = ["*S-1-1-0:(OI)(CI)R"]
            if grant_current:
                grants.append(f"*{identity['sid']}:(OI)(CI)F")
            result = subprocess.run([str(real_icacls), str(root), "/grant", *grants], capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            for name in names:
                (source / name).write_text("fixture\n", encoding="utf-8")
            setup = subprocess.run([
                POWERSHELL, "-NoProfile", "-Command",
                "$ErrorActionPreference = 'Stop'; "
                "foreach ($item in Get-ChildItem -LiteralPath $env:ACL_SOURCE) { "
                "$acl = Get-Acl -LiteralPath $item.FullName; "
                "$acl.SetAccessRuleProtection($false, $true); "
                "Set-Acl -LiteralPath $item.FullName -AclObject $acl; "
                "Move-Item -LiteralPath $item.FullName -Destination $env:ACL_ROOT }; "
                "foreach ($item in Get-ChildItem -LiteralPath $env:ACL_ROOT) { "
                "$acl = Get-Acl -LiteralPath $item.FullName; "
                "$entries = @($acl.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier]) | "
                "ForEach-Object { $_.IdentityReference.Value }); "
                "[pscustomobject]@{protected = $acl.AreAccessRulesProtected; "
                "hasRootEntry = $entries -contains 'S-1-1-0'} | ConvertTo-Json -Compress }",
            ], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(setup.returncode, 0, setup.stderr)
            candidates = [json.loads(line) for line in setup.stdout.splitlines()]
            self.assertEqual(len(candidates), len(names))
            for candidate in candidates:
                self.assertEqual(candidate, {"protected": False, "hasRootEntry": False})
            (root / "z-later.txt").write_text("fixture\n", encoding="utf-8")
            stub = base / "stub"
            stub.mkdir()
            (stub / "icacls.cmd").write_text(
                '@echo off\n'
                'echo %~1 %~2>>"%ACL_CALL_LOG%"\n'
                'if "%~1"=="%ACL_FAIL_PATH%" (\n'
                '  echo fixture access denied 1>&2\n'
                '  exit /b 5\n'
                ')\n'
                '"%ACL_REAL_ICACLS%" %*\n'
                'exit /b %errorlevel%\n', encoding="utf-8",
            )
            env.update(ACL_REAL_ICACLS=str(real_icacls), ACL_CALL_LOG=str(base / "calls.txt"))
            env["PATH"] = str(real_icacls.parent) + os.pathsep + env["PATH"]
            yield root, stub, env

    @unittest.skipUnless(POWERSHELL, "requires Windows and powershell")
    def test_real_script_root_grant_stderr_continues(self):
        with self.repair_root(["a-repairable.txt"]) as (root, stub, env):
            env.update(ACL_FAIL_PATH=str(root), PATH=str(stub) + os.pathsep + env["PATH"])
            summary = self.run_script(root, env=env)
            self.assertEqual(summary, {"scanned": "2", "repaired": "1", "failed": "0", "granted": "0"})
            self.assertIn(f"{root} /grant", Path(env["ACL_CALL_LOG"]).read_text(encoding="utf-8"))

    @unittest.skipUnless(POWERSHELL, "requires Windows and powershell")
    def test_real_script_repair_stderr_continues(self):
        with self.repair_root(["a-stubborn.txt", "b-repairable.txt"], grant_current=True) as (root, stub, env):
            stubborn = root / "a-stubborn.txt"
            env.update(ACL_FAIL_PATH=str(stubborn), PATH=str(stub) + os.pathsep + env["PATH"])
            summary = self.run_script(root, env=env)
            self.assertEqual(summary, {"scanned": "3", "repaired": "1", "failed": "1", "granted": "0"})
            calls = Path(env["ACL_CALL_LOG"]).read_text(encoding="utf-8").splitlines()
            self.assertEqual(calls, [
                f"{stubborn} /setowner", f"{stubborn} /reset",
                f"{root / 'b-repairable.txt'} /setowner", f"{root / 'b-repairable.txt'} /reset",
            ])

    @unittest.skipUnless(POWERSHELL, "requires Windows and powershell")
    def test_real_script_repairs_moved_file(self):
        with self.repair_root(["a-repairable.txt"], grant_current=True) as (root, stub, env):
            summary = self.run_script(root, env=env)
            self.assertEqual(summary, {"scanned": "2", "repaired": "1", "failed": "0", "granted": "0"})

    @unittest.skipUnless(POWERSHELL, "requires Windows and powershell")
    def test_real_script_dry_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            nested = root / "nested"
            nested.mkdir()
            (root / "first.txt").write_text("fixture\n", encoding="utf-8")
            (nested / "second.txt").write_text("fixture\n", encoding="utf-8")
            script = Path(codex_run.__file__).resolve().with_name("codex_sandbox_acl.ps1")
            result = subprocess.run([
                POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
                "-Root", str(root), "-DryRun",
            ], capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
            self.assertRegex(lines[-1], r"^(?:skipped=root-not-owned|scanned=3 repaired=0 failed=0 granted=[01])$")


class ChildProcessTests(unittest.TestCase):
    session_id = "11111111-1111-4111-8111-111111111111"
    rollout = f"rollout-2026-01-01T00-00-00-{session_id}.jsonl"
    other_rollout = "rollout-2026-01-01T00-00-00-22222222-2222-4222-8222-222222222222.jsonl"

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = self.enterContext((self.home / "run.log").open("w+b"))
        self.started = 1_700_000_000_000_000_000

    def test_stdin_and_combined_log(self):
        child = mock.Mock()
        child.wait.return_value = 7
        prompt = object()
        with mock.patch.object(codex_run.subprocess, "Popen", return_value=child) as popen:
            self.assertEqual(codex_run.run_codex(["fixture-codex", "exec"], prompt, self.log), 7)
        popen.assert_called_once_with(["fixture-codex", "exec"], stdin=prompt, stdout=self.log, stderr=subprocess.STDOUT)
        child.wait.assert_called_once_with(timeout=30)

    def test_interrupt_terminates_and_waits(self):
        child = mock.Mock()
        child.wait.side_effect = [KeyboardInterrupt(), 0]
        with mock.patch.object(codex_run.subprocess, "Popen", return_value=child):
            with self.assertRaises(KeyboardInterrupt):
                codex_run.run_codex(["fixture-codex"], object(), self.log)
        child.terminate.assert_called_once_with()
        self.assertEqual(child.wait.call_args_list, [mock.call(timeout=30), mock.call(timeout=5)])

    def test_interrupt_kills_unresponsive_child(self):
        child = mock.Mock()
        child.wait.side_effect = [KeyboardInterrupt(), subprocess.TimeoutExpired("fixture-codex", 5), 0]
        with mock.patch.object(codex_run.subprocess, "Popen", return_value=child):
            with self.assertRaises(KeyboardInterrupt):
                codex_run.run_codex(["fixture-codex"], object(), self.log)
        child.kill.assert_called_once_with()

    def run_with_polls(self, actions, stall_minutes=1):
        child = mock.Mock(pid=1234)
        actions = iter(actions)
        elapsed = 0
        stderr = io.StringIO()
        command = ["fixture-codex"]

        def wait(timeout=None):
            nonlocal elapsed
            if timeout is None:
                elapsed += 600
                return 7
            action = next(actions, ...)
            if action is ...:
                return 7
            self.assertEqual(timeout, 20)
            elapsed += timeout
            if action is not None:
                action()
            raise subprocess.TimeoutExpired(command, timeout)

        child.wait.side_effect = wait
        with (
            mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home)}),
            mock.patch.object(codex_run, "STALL_POLL_SECONDS", 20),
            mock.patch.object(codex_run.time, "monotonic", side_effect=lambda: elapsed),
            mock.patch.object(codex_run.time, "time_ns", return_value=self.started),
            mock.patch.object(codex_run.subprocess, "Popen", return_value=child),
            contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(codex_run.run_codex(command, object(), self.log, stall_minutes=stall_minutes), 7)
        child.kill.assert_not_called()
        child.terminate.assert_not_called()
        child.send_signal.assert_not_called()
        if not stall_minutes:
            child.wait.assert_called_once_with()
        self.log.seek(0)
        log_lines = self.log.read().decode("utf-8").splitlines()
        self.assertEqual([line for line in log_lines if line.startswith("STALL:")], stderr.getvalue().splitlines())
        return stderr.getvalue().splitlines()

    def write_session(self, name, content, since_start):
        session = self.home / "sessions" / "2026" / "01" / "01" / name
        session.parent.mkdir(parents=True, exist_ok=True)
        session.write_bytes(content)
        mtime = self.started + since_start * 1_000_000_000
        os.utime(session, ns=(mtime, mtime))

    def grow_log(self):
        os.write(self.log.fileno(), b"progress\n")

    def write_header(self):
        os.write(self.log.fileno(), HEADER.replace("fixture-session", self.session_id).encode("utf-8"))

    def test_still_run_warns_once_and_keeps_waiting(self):
        self.write_session("stale.jsonl", b"old session", -1)
        self.assertEqual(self.run_with_polls([None] * 8), [
            "STALL: no progress for 1 minutes (log 0 bytes, session file none); the run is still alive, pid 1234",
        ])

    def test_log_growth_prevents_warning(self):
        self.assertEqual(self.run_with_polls([None, self.grow_log] * 5), [])

    def test_session_size_and_mtime_changes_prevent_warning(self):
        self.assertEqual(self.run_with_polls([
            None, lambda: self.write_session("active.jsonl", b"entry", 1),
            None, lambda: self.write_session("active.jsonl", b"entries", 1),
            None, lambda: self.write_session("active.jsonl", b"entries", 2),
            None, None,
        ]), [])

    def test_other_rollout_growth_does_not_mask_stall(self):
        self.write_session(self.rollout, b"own session", -600)
        other_writes = [
            partial(self.write_session, self.other_rollout, b"x" * index, index)
            for index in range(1, 9)
        ]
        with mock.patch.object(codex_run.os, "walk", wraps=codex_run.os.walk) as walk:
            warnings = self.run_with_polls([self.write_header, *other_writes])
        self.assertEqual(len(warnings), 1)
        self.assertIn(f"session file {self.rollout}", warnings[0])
        walk.assert_called_once_with(self.home / "sessions")

    def test_own_rollout_growth_prevents_warning(self):
        with mock.patch.object(codex_run.os, "walk", wraps=codex_run.os.walk) as walk:
            self.assertEqual(self.run_with_polls([
                self.write_header, lambda: self.write_session(self.rollout, b"old", -600),
                lambda: self.write_session(self.rollout, b"entries", -600), None,
                lambda: self.write_session(self.rollout, b"entries", 2), None, None,
            ]), [])
        self.assertEqual(walk.call_count, 2)

    def test_newest_rollout_counts_until_session_id_line_is_complete(self):
        partial_header = HEADER.replace("fixture-session", self.session_id).split(self.session_id, 1)[0]
        partial_header += self.session_id[:8]
        other_writes = [
            partial(self.write_session, self.other_rollout, b"x" * index, index)
            for index in range(1, 7)
        ]
        self.assertEqual(self.run_with_polls([
            partial(os.write, self.log.fileno(), partial_header.encode("utf-8")), *other_writes,
        ]), [])

    def test_zero_disables_stall_check(self):
        with mock.patch.object(codex_run, "newest_session") as newest:
            self.assertEqual(self.run_with_polls([None] * 8, stall_minutes=0), [])
        newest.assert_not_called()

    def test_progress_rearms_warning(self):
        def resume_progress():
            self.write_session("other.jsonl", b"entry", 1)
            self.write_session("active.jsonl", b"entry", 2)

        warnings = self.run_with_polls([None] * 5 + [resume_progress] + [None] * 5)
        self.assertEqual(len(warnings), 2)
        self.assertIn("session file none", warnings[0])
        self.assertIn("session file active.jsonl", warnings[1])


if __name__ == "__main__":
    unittest.main()
