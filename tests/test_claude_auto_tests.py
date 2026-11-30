"""Tests for the automatic Claude Code test hooks (.claude/hooks/lhr_auto_tests.py).

Synthetic projects in temporary directories only; no Claude Code installation is needed. Skipped when
.claude/ is absent (for example in an sdist). Everything except ``ContainmentIntegrationTest`` uses an
injected fake sandbox (plain subprocess, NO isolation) to test the policy, the runner and the reporting.
``ContainmentIntegrationTest`` needs the real /usr/bin/bwrap and LHR_CONTAINMENT_TESTS=1 (owner's Gate 2
run on the HP); it is skipped otherwise, and a skip is not a containment pass.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
HOOK_PATH = ROOT / ".claude" / "hooks" / "lhr_auto_tests.py"
SETTINGS_PATH = ROOT / ".claude" / "settings.json"
GUARD_PATH = ROOT / ".claude" / "hooks" / "guard.py"
GUARD_SHA256_D1F2278 = "dfa2de11b3c30573f1572ae2686ac7fe7be565aac75665eeb81bb0c277e24279"
PRETOOLUSE_D1F2278 = [{"matcher": "Edit|Write|MultiEdit|NotebookEdit|Bash", "hooks": [{
    "type": "command", "command": "python3 -B \"$CLAUDE_PROJECT_DIR\"/.claude/hooks/guard.py",
    "timeout": 30, "onFailure": "block"}]}]

PASSING = "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
FAILING = ("import unittest\nclass T(unittest.TestCase):\n    def test_bad(self):\n"
           "        self.assertEqual(1, 2, 'synthetic failure')\n")


def _pids_with(token):
    """Host pids whose command line contains token, with their session id (from /proc/<pid>/stat)."""
    found = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            if token.encode() in Path("/proc", pid, "cmdline").read_bytes():
                stat_fields = Path("/proc", pid, "stat").read_text().rsplit(")", 1)[1].split()
                found[int(pid)] = int(stat_fields[3])          # field 6 of stat: session id
        except (OSError, IndexError, ValueError):
            pass
    return found


def _run_in_thread(fn):
    """Run fn() in a thread; return (thread, box) where box gets ("ok", value) or ("raised", exception)."""
    import threading
    box = {}

    def target():
        try:
            box["result"] = ("ok", fn())
        except BaseException as exc:                              # noqa: BLE001 - reported to the test
            box["result"] = ("raised", exc)
    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, box


def _wait_for(predicate, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(0.1)
    return predicate()


def _remaining(token, timeout):
    """Wait up to timeout for every process with token to disappear; return those still alive."""
    _wait_for(lambda: not _pids_with(token), timeout)
    return _pids_with(token)


def _load_hook():
    spec = importlib.util.spec_from_file_location("lhr_auto_tests_under_test", HOOK_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd,
                          capture_output=True, text=True, check=False)


@unittest.skipUnless(HOOK_PATH.is_file(), ".claude/ is not shipped in the sdist")
class AutoTestsBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hook = _load_hook()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        os.makedirs(base / "project")
        self.root = os.path.realpath(base / "project")
        runtime = base / "runtime"
        runtime.mkdir()
        env = {k: v for k, v in os.environ.items() if k != self.hook.CHILD_MARK}
        env["XDG_RUNTIME_DIR"] = str(runtime)
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    # --- synthetic project helpers
    def make_project(self, tests=None, git=True, opt_in=True, stubs=True):
        """Synthetic project. Unless stubs=False, every module in FAST_EXCLUDED gets a passing stub (if not given),
        so that the fast set's exclusions exist."""
        tests = {"test_ok.py": PASSING} if tests is None else dict(tests)
        if stubs:
            for module in self.hook.FAST_EXCLUDED:
                tests.setdefault(module.rsplit(".", 1)[1] + ".py", PASSING)
        os.makedirs(os.path.join(self.root, "tests"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "linux_health_reporter"), exist_ok=True)
        Path(self.root, "tests", "__init__.py").write_text("", encoding="utf-8")
        for name, body in tests.items():
            Path(self.root, "tests", name).write_text(body, encoding="utf-8")
        if git:
            _git(self.root, "init", "-q")
        if opt_in:
            self.write_opt_in()

    def write_opt_in(self, text=None, mode=0o600):
        os.makedirs(os.path.join(self.root, ".claude"), exist_ok=True)
        path = Path(self.root, ".claude", "auto-tests.local")
        path.write_text("lhr-auto-tests v1\ncontainment=isolated\n" if text is None else text, encoding="utf-8")
        os.chmod(path, mode)
        return path

    def payload(self, mode="auto", rel="tests/test_ok.py", tool="Edit", **extra):
        data = {"permission_mode": mode, "tool_name": tool,
                "tool_input": {"file_path": os.path.join(self.root, rel)}}
        data.update(extra)
        return data

    def call(self, event, payload, launcher="fake"):
        launcher = self.hook.launch if launcher == "fake" else launcher
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
            rc = self.hook.main([event], stdin=io.StringIO(json.dumps(payload)), launcher=launcher, root=self.root)
        return rc, out.getvalue(), err.getvalue()

    def assertNotRun(self, event, rc, out, err, reason):
        text = out + err
        self.assertIn("NOT run", text)
        self.assertIn(reason, text)
        self.assertIn("not a pass", text)
        if event == "post-edit":
            self.assertEqual(0, rc)
            self.assertEqual("PostToolUse", json.loads(out)["hookSpecificOutput"]["hookEventName"])
        else:
            self.assertEqual(0, rc)
            self.assertNotIn("decision", json.loads(out))


class PolicyTest(AutoTestsBase):
    def test_without_opt_in_both_hooks_are_inert(self):
        self.make_project(opt_in=False)
        for event in ("post-edit", "stop"):
            with self.subTest(event=event):
                self.assertEqual((0, "", ""), self.call(event, self.payload(), launcher=self.fail_launcher))

    @staticmethod
    def fail_launcher(*_args, **_kwargs):
        raise AssertionError("must not launch")

    def test_only_auto_mode_runs(self):
        self.make_project()
        for mode in ("default", "plan", "acceptEdits", "bypassPermissions", "dontAsk", "AUTO", None, ""):
            for event in ("post-edit", "stop"):
                with self.subTest(mode=mode, event=event):
                    rc, out, err = self.call(event, self.payload(mode=mode), launcher=self.fail_launcher)
                    self.assertNotRun(event, rc, out, err, "auto mode")
        payload = self.payload()
        del payload["permission_mode"]
        self.assertNotRun("post-edit", *self.call("post-edit", payload, launcher=self.fail_launcher), "auto mode")
        self.assertEqual((0, "", ""), self.call("post-edit", self.payload()))

    def test_opt_in_must_be_exact_regular_private_and_owned(self):
        self.make_project(opt_in=False)
        bad = {
            "wrong content": dict(text="yes\n"),
            "basic containment": dict(text="lhr-auto-tests v1\ncontainment=basic\n"),
            "extra line": dict(text="lhr-auto-tests v1\ncontainment=isolated\nmore\n"),
            "group writable": dict(mode=0o620),
            "world writable": dict(mode=0o602),
            "too large": dict(text="lhr-auto-tests v1\ncontainment=isolated\n" + "#" * 300),
        }
        for name, kwargs in bad.items():
            with self.subTest(case=name):
                self.write_opt_in(**kwargs)
                rc, out, err = self.call("post-edit", self.payload(), launcher=self.fail_launcher)
                self.assertNotRun("post-edit", rc, out, err, "auto-tests.local")
        path = self.write_opt_in()
        target = Path(self.root, "elsewhere")
        target.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        path.unlink()
        path.symlink_to(target)
        self.assertNotRun("stop", *self.call("stop", self.payload(), launcher=self.fail_launcher), "symlink")
        path.unlink()
        self.write_opt_in()
        with mock.patch.object(self.hook.os, "getuid", return_value=os.getuid() + 1):
            self.assertNotRun("post-edit", *self.call("post-edit", self.payload(), launcher=self.fail_launcher),
                              "auto-tests.local is not owned")

    def test_tracked_opt_in_is_refused(self):
        self.make_project()
        _git(self.root, "add", "-f", ".claude/auto-tests.local")
        for event in ("post-edit", "stop"):
            with self.subTest(event=event):
                self.assertNotRun(event, *self.call(event, self.payload()), "is tracked by git")
        Path(self.root, ".git", "index").write_bytes(b"corrupt")
        self.assertNotRun("post-edit", *self.call("post-edit", self.payload()), "could not tell")

    def test_edit_trigger(self):
        self.make_project()
        os.makedirs(os.path.join(self.root, "docs"), exist_ok=True)
        outside = tempfile.mkdtemp()
        self.addCleanup(lambda: os.path.isdir(outside) and __import__("shutil").rmtree(outside))
        Path(outside, "x.py").write_text("", encoding="utf-8")
        os.symlink(os.path.join(outside, "x.py"), os.path.join(self.root, "tests", "link.py"))
        cases = {
            ("Edit", "tests/test_ok.py"): True, ("Write", "linux_health_reporter/a.py"): True,
            ("MultiEdit", "tests/sub/b.py"): True, ("Edit", "docs/a.py"): False, ("Edit", "tests/a.md"): False,
            ("Edit", "README.md"): False, ("NotebookEdit", "tests/a.py"): False, ("Bash", "tests/a.py"): False,
            ("Edit", "tests/link.py"): False, ("Edit", "../outside.py"): False,
        }
        for (tool, rel), expected in cases.items():
            with self.subTest(tool=tool, rel=rel):
                self.assertIs(expected, self.hook.edit_triggers(self.payload(tool=tool, rel=rel), self.root))
        self.assertFalse(self.hook.edit_triggers({"tool_name": "Edit", "tool_input": {"file_path": "tests/a.py"}},
                                                 self.root))
        self.assertFalse(self.hook.edit_triggers({"tool_name": "Edit", "tool_input": {}}, self.root))
        self.assertEqual((0, "", ""), self.call("post-edit", self.payload(rel="README.md"),
                                                launcher=self.fail_launcher))

    def test_anti_recursion_is_reported_not_passed(self):
        self.make_project()
        os.environ[self.hook.CHILD_MARK] = "1"
        for event in ("post-edit", "stop"):
            with self.subTest(event=event):
                self.assertNotRun(event, *self.call(event, self.payload(), launcher=self.fail_launcher),
                                  "anti-recursion")

    def test_unknown_event_fails(self):
        with mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(2, self.hook.main(["other"], stdin=io.StringIO("{}")))


class ExecutionTest(AutoTestsBase):
    def test_passing_fast_suite_is_silent(self):
        self.make_project()
        self.assertEqual((0, "", ""), self.call("post-edit", self.payload()))

    def test_failing_fast_suite_exits_2_with_bounded_tail(self):
        self.make_project({"test_ok.py": FAILING + "\n" * 0, "test_review_gate_concurrency.py": PASSING})
        rc, out, err = self.call("post-edit", self.payload())
        self.assertEqual(2, rc)
        self.assertEqual("", out)
        self.assertIn("FAILED", err)
        self.assertIn("synthetic failure", err)
        noisy = "import unittest\nclass T(unittest.TestCase):\n" + "".join(
            f"    def test_{i}(self):\n        print('x' * 300)\n        self.fail('n{i}')\n" for i in range(60))
        self.make_project({"test_ok.py": noisy, "test_review_gate_concurrency.py": PASSING})
        rc, out, err = self.call("post-edit", self.payload())
        self.assertEqual(2, rc)
        body = err.split(":\n", 1)[1]
        self.assertLessEqual(len(body.rstrip("\n")), self.hook.TAIL_CHARS)
        self.assertLessEqual(len(body.rstrip("\n").splitlines()), self.hook.TAIL_LINES)

    def test_fast_suite_excludes_the_slow_module_and_stop_runs_it(self):
        self.make_project({"test_ok.py": PASSING, "test_review_gate_concurrency.py": FAILING})
        self.assertEqual((0, "", ""), self.call("post-edit", self.payload()))
        rc, out, _ = self.call("stop", self.payload())
        self.assertEqual(0, rc)
        self.assertEqual("block", json.loads(out)["decision"])
        self.assertIn("synthetic failure", json.loads(out)["reason"])

    def test_stop_blocks_once_then_only_informs(self):
        self.make_project({"test_ok.py": FAILING, "test_review_gate_concurrency.py": PASSING})
        rc, out, _ = self.call("stop", self.payload(stop_hook_active=False))
        self.assertEqual("block", json.loads(out)["decision"])
        rc, out, _ = self.call("stop", self.payload(stop_hook_active=True))
        self.assertEqual(0, rc)
        data = json.loads(out)
        self.assertNotIn("decision", data)
        self.assertIn("FAILING", data["systemMessage"])

    def test_stop_without_python_changes_does_not_run(self):
        self.make_project({"test_ok.py": FAILING, "test_review_gate_concurrency.py": PASSING})
        _git(self.root, "add", "tests")
        _git(self.root, "commit", "-q", "-m", "synthetic")
        self.assertEqual((0, "", ""), self.call("stop", self.payload()))
        Path(self.root, "tests", "test_new.py").write_text(PASSING, encoding="utf-8")
        self.assertEqual("block", json.loads(self.call("stop", self.payload())[1])["decision"])

    def test_stop_git_failure_is_not_a_clean_tree(self):
        self.make_project({"test_ok.py": FAILING, "test_review_gate_concurrency.py": PASSING})
        fake_git = Path(self.root).parent / "fake-git"
        fake_git.write_text("#!/bin/sh\ncase \"$*\" in *ls-files*) exit 1;; esac\necho 'fatal: broken' >&2\nexit 128\n",
                            encoding="utf-8")
        os.chmod(fake_git, 0o755)
        launch = self.hook.launch

        def with_fake_git(argv_for_fd, deadline):
            return launch(lambda fd: argv_for_fd(fd)[:-1] + [str(fake_git)], deadline)

        rc, out, _ = self.call("stop", self.payload(), launcher=with_fake_git)
        self.assertEqual("block", json.loads(out)["decision"])

    def test_discovery_problems_are_never_a_pass(self):
        cases = {
            "import error": {"test_ok.py": "import no_such_module_lhr\n", "test_review_gate_concurrency.py": PASSING},
            "empty suite": {},
            "stale exclusion": {"test_ok.py": PASSING},
        }
        for name, tests in cases.items():
            with self.subTest(case=name):
                for f in Path(self.root, "tests").glob("*.py") if Path(self.root, "tests").is_dir() else []:
                    f.unlink()
                self.make_project(tests, stubs=name != "stale exclusion")
                rc, out, err = self.call("post-edit", self.payload())
                self.assertEqual(2, rc)
                self.assertIn("discovery problem", err)

    def test_missing_or_bad_report_is_not_a_pass(self):
        self.make_project()
        for name, result in {"no report": (None, "crash", 1), "not a dict": ([], "", 0),
                             "unknown state": ({"state": "weird"}, "", 0)}.items():
            with self.subTest(case=name):
                rc, out, err = self.call("post-edit", self.payload(), launcher=lambda *_a, r=result: r)
                self.assertNotRun("post-edit", rc, out, err, "")
        ok_but_rc = ({"state": "ran", "ok": True, "tests_run": 3, "executed": 3, "failures": 0, "errors": 0}, "out", 1)
        self.assertEqual(2, self.call("post-edit", self.payload(), launcher=lambda *_a: ok_but_rc)[0])
        ok_rc0 = ({"state": "ran", "ok": True, "tests_run": 3, "executed": 3, "failures": 0, "errors": 0}, "out", 0)
        self.assertEqual((0, "", ""), self.call("post-edit", self.payload(), launcher=lambda *_a: ok_rc0))
        zero = ({"state": "ran", "ok": True, "tests_run": 0, "failures": 0, "errors": 0}, "out", 0)
        self.assertEqual(2, self.call("post-edit", self.payload(), launcher=lambda *_a: zero)[0])
        probe = ({"state": "containment_failed", "probe": {"network_blocked": False, "fds": [0]}}, "", 0)
        self.assertNotRun("stop", *self.call("stop", self.payload(), launcher=lambda *_a: probe), "network_blocked")

    def test_internal_errors_are_reported(self):
        self.make_project()

        def boom(*_a):
            raise RuntimeError("synthetic")

        rc, out, err = self.call("post-edit", self.payload(), launcher=boom)
        self.assertEqual(2, rc)
        self.assertIn("hook error (RuntimeError)", err)
        rc, out, _ = self.call("stop", self.payload(), launcher=boom)
        self.assertEqual(0, rc)
        self.assertIn("hook error (RuntimeError)", json.loads(out)["systemMessage"])

    def test_timeout_kills_the_process_group(self):
        """Fake sandbox: a grandchild in the runner's process group is seen alive, then killed by the timeout.
        (Descendants that leave the group with setsid() need the PID namespace: Gate 2 integration test.)"""
        token = "lhr-synthetic-" + hashlib.sha256(os.urandom(8)).hexdigest()[:12]
        slow = ("import subprocess, sys, time, unittest\nclass T(unittest.TestCase):\n    def test_slow(self):\n"
                f"        subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)', '{token}'])\n"
                "        time.sleep(120)\n")
        self.make_project({"test_ok.py": slow})
        started = time.monotonic()
        with mock.patch.object(self.hook, "MIN_RUN", 0.5):
            thread, box = _run_in_thread(lambda: self.hook.run_contained(
                self.root, "post-edit", time.monotonic() + 3, launcher=self.hook.launch))
            seen = _wait_for(lambda: _pids_with(token), 3)
            thread.join(30)
        self.assertTrue(seen, "the grandchild never started: the timeout scenario did not run")
        kind, value = box["result"]
        self.assertEqual("raised", kind, value)
        self.assertIsInstance(value, self.hook.NotRun)
        self.assertIn("time budget", str(value))
        self.assertLess(time.monotonic() - started, 3 + self.hook.TERM_GRACE + self.hook.KILL_WAIT + 3)
        self.assertEqual({}, _remaining(token, 3))

    def test_containment_message_names_environment_without_values(self):
        self.make_project()
        report = ({"state": "containment_failed", "probe": {"env_allowlist": False, "fds": [0]},
                   "env_diag": {"unexpected": ["LHR_SYNTH_EXTRA"], "missing": [], "wrong_value": ["HOME"]}}, "", 0)
        rc, out, err = self.call("post-edit", self.payload(), launcher=lambda *_a: report)
        self.assertNotRun("post-edit", rc, out, err, "env_allowlist")
        self.assertIn("LHR_SYNTH_EXTRA", out)
        self.assertIn("HOME", out)

    def test_output_is_bounded_and_fully_drained(self):
        loud = ("import sys, unittest\nclass T(unittest.TestCase):\n    def test_loud(self):\n"
                "        sys.stderr.write('y' * (20 * 1024 * 1024))\n")
        self.make_project({"test_ok.py": loud})
        outcome, _detail = self.hook.run_contained(self.root, "post-edit", time.monotonic() + 60,
                                                  launcher=self.hook.launch)
        self.assertEqual("passed", outcome)
        report, output, rc = self.hook.launch(
            lambda fd: [sys.executable, "-c", f"import os, sys\nsys.stdout.write('z' * (30 * 1024 * 1024))\n"
                                              f"os.write({fd}, b'{{}}')"], time.monotonic() + 30)
        self.assertEqual(0, rc)
        self.assertEqual({}, report)
        self.assertLessEqual(len(output), self.hook.OUT_KEEP)

    def test_oversized_or_late_report_is_not_a_pass(self):
        big = self.hook.REPORT_MAX + 10
        report, _out, rc = self.hook.launch(
            lambda fd: [sys.executable, "-c", f"import os\nos.write({fd}, b'[' + b'0,' * {big // 2} + b'0]')"],
            time.monotonic() + 30)
        self.assertEqual(0, rc)
        self.assertIsNone(report)
        started = time.monotonic()
        with self.assertRaises(self.hook.NotRun) as ctx:
            self.hook.launch(lambda fd: [sys.executable, "-c", "import time; time.sleep(60)"], time.monotonic() + 2)
        self.assertIn("time budget", str(ctx.exception))
        self.assertLess(time.monotonic() - started, 2 + self.hook.TERM_GRACE + self.hook.KILL_WAIT + 2)

    def test_sockets_and_fifos_in_the_checkout_are_refused(self):
        self.make_project()
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        sock.bind(os.path.join(self.root, "tests", "synthetic.sock"))
        for event in ("post-edit", "stop"):
            with self.subTest(event=event):
                self.assertNotRun(event, *self.call(event, self.payload(), launcher=PolicyTest.fail_launcher),
                                  "sockets, FIFOs or device nodes")
        sock.close()
        os.unlink(os.path.join(self.root, "tests", "synthetic.sock"))
        os.mkfifo(os.path.join(self.root, "linux_health_reporter", "synthetic.fifo"))
        self.assertNotRun("post-edit", *self.call("post-edit", self.payload(), launcher=PolicyTest.fail_launcher),
                          "synthetic.fifo")

    def test_nested_mounts_under_the_checkout_are_refused(self):
        self.make_project()
        info = Path(self.root).parent / "mountinfo"
        info.write_text(f"36 1 0:1 / / rw - ext4 /dev/x rw\n"
                        f"40 36 0:2 / {self.root} rw - ext4 /dev/x rw\n"
                        f"41 40 0:3 / {self.root}/with\\040space rw - tmpfs t rw\n"
                        f"42 36 0:4 / {self.root}-sibling rw - tmpfs t rw\n", encoding="utf-8")
        self.assertEqual([self.root + "/with space"], self.hook.nested_mounts([self.root], str(info)))
        # the same parser serves the in-sandbox probe (tops /src and /usr): synthetic table, no privileges needed
        info.write_text("1 0 0:1 / / rw - tmpfs t rw\n2 1 0:2 / /usr ro - ext4 x ro\n3 2 0:3 / /usr/lib/x ro - t t ro\n"
                        "4 1 0:4 / /src ro - ext4 x ro\n5 4 0:5 / /src/.git/m ro - t t ro\n6 1 0:6 / /srcx ro - t t ro\n",
                        encoding="utf-8")
        self.assertEqual(["/usr/lib/x", "/src/.git/m"], self.hook.nested_mounts(["/src", "/usr"], str(info)))
        for bad in ("", "1 0 0:1 /\n"):
            with self.subTest(mountinfo=bad):
                info.write_text(bad, encoding="utf-8")
                with self.assertRaises(ValueError):
                    self.hook.nested_mounts(["/src"], str(info))
        with self.assertRaises(OSError):
            self.hook.nested_mounts(["/src"], str(info) + ".missing")
        with mock.patch.object(self.hook, "nested_mounts", return_value=["x"]):
            self.assertNotRun("post-edit", *self.call("post-edit", self.payload(), launcher=PolicyTest.fail_launcher),
                              "nested mount")
        with mock.patch.object(self.hook, "nested_mounts", side_effect=OSError("synthetic")):
            self.assertNotRun("post-edit", *self.call("post-edit", self.payload(), launcher=PolicyTest.fail_launcher),
                              "cannot read the mount table")

    def test_incomplete_scan_of_the_checkout_is_refused(self):
        """C2: a path that cannot be inspected but may be reachable makes the scan incomplete (refusal); one that
        is unreachable by path (no search permission) does not. Simulated with mocks: the workspace runs as root."""
        self.make_project()
        locked = os.path.join(self.root, "tests", "locked")
        os.makedirs(locked)
        Path(locked, "f").write_text("", encoding="utf-8")
        real_lstat, real_access, real_scandir = os.lstat, os.access, os.scandir

        def lstat(path, *a, **k):
            if str(path).startswith(locked + os.sep):
                raise PermissionError(13, "synthetic", str(path))
            return real_lstat(path, *a, **k)

        def scandir(path="."):
            if str(path) == locked:
                raise PermissionError(13, "synthetic", str(path))
            return real_scandir(path)

        def lstat_eio(path, *a, **k):
            if str(path).startswith(locked + os.sep):
                raise OSError(5, "synthetic I/O error", str(path))
            return real_lstat(path, *a, **k)

        for name, patches, refused in (
                ("entry not statable, parent searchable", {"lstat": lstat}, True),
                ("entry I/O error (never read as unreachable)",
                 {"lstat": lstat_eio, "access": lambda p, m: p != locked and real_access(p, m)}, True),
                ("entry not statable, parent not searchable", {"lstat": lstat, "access": lambda p, m: p != locked and real_access(p, m)}, False),
                ("directory not listable but searchable", {"scandir": scandir}, True),
                ("directory neither listable nor searchable", {"scandir": scandir, "access": lambda p, m: p != locked and real_access(p, m)}, False)):
            with self.subTest(case=name), mock.patch.multiple(os, **patches):
                special, incomplete = self.hook.scan_special([self.root])
                self.assertEqual(refused, bool(incomplete), incomplete)
                self.assertEqual([], special)
        with mock.patch.object(os, "lstat", lstat):
            self.assertNotRun("post-edit", *self.call("post-edit", self.payload(), launcher=PolicyTest.fail_launcher),
                              "could not inspect the whole checkout")
        missing = self.hook.scan_special([os.path.join(self.root, "no-such-dir")])
        self.assertTrue(missing[1], "a missing top is an incomplete scan")

    def test_all_skipped_suite_is_not_a_pass(self):
        skipped = ("import unittest\nclass T(unittest.TestCase):\n    @unittest.skip('synthetic')\n"
                   "    def test_a(self):\n        pass\n")
        self.make_project({"test_ok.py": skipped})
        rc, out, err = self.call("post-edit", self.payload())
        self.assertEqual(2, rc)
        self.assertIn("no test was actually executed", err)
        report, _out, _rc = self.hook.launch(lambda fd: [sys.executable, "-I", "-B", "-c", self.hook.RUNNER, self.root,
                                                        "post-edit", ",".join(self.hook.FAST_EXCLUDED), "1", str(fd),
                                                        "git"], time.monotonic() + 60)
        self.assertEqual((1, 0, False), (report["tests_run"], report["executed"], report["ok"]), report)
        only_skips = ({"state": "ran", "ok": True, "tests_run": 5, "executed": 0, "skipped": 5, "failures": 0,
                       "errors": 0}, "", 0)
        self.assertEqual(2, self.call("post-edit", self.payload(), launcher=lambda *_a: only_skips)[0])

    def test_any_exceptional_exit_kills_the_sandbox(self):
        """C2 (C-F03b): an unexpected error while reading (not only the timeout) terminates the launched process."""
        token = "lhr-exc-" + hashlib.sha256(os.urandom(8)).hexdigest()[:12]
        seen = {}

        class Boom:
            def __init__(self):
                self.map = {}

            def register(self, fileobj, events, data=None):
                self.map[fileobj] = data

            def get_map(self):
                return self.map

            def select(self, timeout=None):
                seen["alive"] = _wait_for(lambda: _pids_with(token), 3)
                raise RuntimeError("synthetic selector failure")

            def close(self):
                pass

        with mock.patch.object(self.hook.selectors, "DefaultSelector", Boom), self.assertRaises(RuntimeError):
            self.hook.launch(lambda fd: [sys.executable, "-c", "import time; time.sleep(60)", token],
                             time.monotonic() + 30)
        self.assertTrue(seen.get("alive"), "the process was never seen alive")
        self.assertEqual({}, _remaining(token, 3))

    def test_not_enough_time_left(self):
        self.make_project()
        with self.assertRaises(self.hook.NotRun):
            self.hook.run_contained(self.root, "post-edit", time.monotonic() + 1, launcher=self.hook.launch)

    def test_one_run_per_checkout(self):
        self.make_project()
        import fcntl
        fd = os.open(self.hook.lock_path(self.root), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with mock.patch.dict(self.hook.LOCK_WAIT, {"post-edit": 0.5, "stop": 0.5}):
            for event in ("post-edit", "stop"):
                with self.subTest(event=event):
                    started = time.monotonic()
                    self.assertNotRun(event, *self.call(event, self.payload(), launcher=self.no_launch),
                                      "in progress")
                    self.assertLess(time.monotonic() - started, 5)
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertEqual((0, "", ""), self.call("post-edit", self.payload()))

    @staticmethod
    def no_launch(*_a):
        raise AssertionError("must not launch")

    def test_lock_file_must_be_ours(self):
        self.make_project()
        os.symlink("/dev/null", self.hook.lock_path(self.root))
        self.assertNotRun("post-edit", *self.call("post-edit", self.payload(), launcher=self.no_launch), "cannot open the lock file")


class SandboxCommandTest(AutoTestsBase):
    def argv(self):
        self.make_project()
        with mock.patch.object(self.hook, "usr_program", side_effect=lambda p: p):
            return self.hook.bwrap_argv(self.root, ["/src", "post-edit", "x", "1", "9"])

    def test_isolation_flags(self):
        argv = self.argv()
        self.assertEqual("/usr/bin/bwrap", argv[0])
        for flag in ("--unshare-user", "--unshare-pid", "--unshare-net", "--unshare-ipc", "--unshare-uts",
                     "--disable-userns", "--die-with-parent", "--new-session", "--clearenv"):
            with self.subTest(flag=flag):
                self.assertIn(flag, argv)
        self.assertEqual("ALL", argv[argv.index("--cap-drop") + 1])
        for forbidden in ("--bind", "--dev-bind", "--share-net", "--unshare-all", "--bind-try", "--ro-bind-try",
                          "--userns", "--userns2", "--add-seccomp-fd", "--cap-add", "--uid", "--as-pid-1"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, argv)
        i = argv.index("--tmpfs")
        self.assertEqual(["--size", str(self.hook.TMP_SIZE), "--tmpfs", "/tmp"], argv[i - 2:i + 2])
        cmd = argv[argv.index("--chdir") + 2:]
        self.assertEqual(["-I", "-B", "-c", self.hook.RUNNER], cmd[1:5])

    def test_environment_is_an_allowlist(self):
        argv = self.argv()
        env = {argv[i + 1]: argv[i + 2] for i, a in enumerate(argv) if a == "--setenv"}
        self.assertEqual(dict(self.hook.ENV_ALLOW), env)
        for name in ("GH_TOKEN", "SSH_AUTH_SOCK", "ANTHROPIC_API_KEY", "HTTPS_PROXY", "DISPLAY", "DBUS_SESSION_BUS_ADDRESS"):
            self.assertNotIn(name, env)
        self.assertEqual("/tmp", env["HOME"])
        self.assertEqual("/src", env["PWD"], "bwrap --clearenv keeps PWD; it must be pinned to the checkout")

    def test_layout_is_minimal_fixed_and_flat(self):
        argv = self.argv()
        dests, binds = [], []
        for i, a in enumerate(argv):
            if a in ("--ro-bind", "--symlink"):
                dests.append(argv[i + 2])
                if a == "--ro-bind":
                    binds.append((argv[i + 1], argv[i + 2]))
            elif a in ("--proc", "--dev", "--tmpfs"):
                dests.append(argv[i + 1])
        self.assertEqual(len(dests), len(set(dests)))
        self.assertTrue(set(dests) <= set(self.hook.ALLOWED_DESTS))
        self.assertEqual([("/usr", "/usr"), (self.root, "/src")], binds)
        for d in dests:
            self.assertEqual("/", os.path.dirname(d), d)

    def test_validate_layout_refuses_unsafe_layouts(self):
        self.make_project()
        good = self.hook.layout(self.root)
        self.assertEqual(good, self.hook.validate_layout(list(good), self.root))
        bad = {
            "nested under checkout (CVE-2026-87766)": good + [("tmpfs", None, "/src/x")],
            "nested under usr": good + [("ro-bind", "/usr", "/usr/lib/x")],
            "host path destination": good + [("ro-bind", "/usr", "/home")],
            "writable bind": [("bind", self.root, "/src")] + good[1:],
            "duplicate destination": good + [("tmpfs", None, "/tmp")],
            "relative bind source": [("ro-bind", "usr", "/usr")] + good[1:],
            "symlinked bind source": [op if op[2] != "/src" else ("ro-bind", self.root + "/../project", "/src")
                                      for op in good],
            "checkout missing": [op for op in good if op[2] != "/src"],
        }
        for name, ops in bad.items():
            with self.subTest(case=name):
                with self.assertRaises(self.hook.NotRun):
                    self.hook.validate_layout(ops, self.root)
        with mock.patch.object(self.hook, "ALLOWED_DESTS", self.hook.ALLOWED_DESTS + ("/src/x",)):
            with self.assertRaises(self.hook.NotRun):           # the flat-layout checks, reached on their own
                self.hook.validate_layout(good + [("tmpfs", None, "/src/x")], self.root)
        for root in ("/", "/usr", "/usr/src/x"):
            with self.subTest(root=root), self.assertRaises(self.hook.NotRun):
                self.hook.validate_layout(self.hook.layout(root), root)

    def test_programs_must_resolve_under_usr(self):
        link = Path(self.root).parent / "python3-alt"
        os.symlink("/bin/sh" if os.path.realpath("/bin/sh").startswith("/usr/") else "/usr/bin/env", link)
        self.assertTrue(self.hook.usr_program(str(link)).startswith("/usr/"))
        outside = Path(self.root).parent / "prog"
        outside.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(outside, 0o755)
        with self.assertRaises(self.hook.NotRun):
            self.hook.usr_program(str(outside))

    def test_bwrap_must_be_the_fixed_root_owned_binary(self):
        with mock.patch.object(self.hook, "BWRAP", "/nonexistent/bwrap"), self.assertRaises(self.hook.NotRun):
            self.hook.check_bwrap()
        mine = Path(self.root).parent / "bwrap"
        mine.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(mine, 0o777)
        with mock.patch.object(self.hook, "BWRAP", str(mine)), self.assertRaises(self.hook.NotRun):
            self.hook.check_bwrap()

    def test_production_path_never_runs_without_bwrap(self):
        self.make_project()
        with mock.patch.object(self.hook, "BWRAP", "/nonexistent/bwrap"):
            rc, out, err = self.call("post-edit", self.payload(), launcher=None)
        self.assertNotRun("post-edit", rc, out, err, "containment unavailable")


class ConfigurationTest(AutoTestsBase):
    def test_settings_wire_both_hooks_and_keep_the_guard(self):
        settings = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(PRETOOLUSE_D1F2278, settings["hooks"]["PreToolUse"])
        post = settings["hooks"]["PostToolUse"]
        self.assertEqual("Edit|Write|MultiEdit", post[0]["matcher"])
        stop = settings["hooks"]["Stop"]
        for entries, event in ((post, "post-edit"), (stop, "stop")):
            hook = entries[0]["hooks"][0]
            with self.subTest(event=event):
                self.assertEqual(1, len(entries))
                self.assertEqual("command", hook["type"])
                self.assertTrue(hook["command"].startswith("python3 -I -B \"$CLAUDE_PROJECT_DIR\"/.claude/hooks/"))
                self.assertTrue(hook["command"].endswith("lhr_auto_tests.py " + event))
                self.assertEqual(self.hook.HOOK_TIMEOUT[event], hook["timeout"])
                self.assertNotIn("async", hook)
        self.assertEqual("block", post[0]["hooks"][0]["onFailure"])

    def test_guard_is_byte_identical(self):
        self.assertEqual(GUARD_SHA256_D1F2278, hashlib.sha256(GUARD_PATH.read_bytes()).hexdigest())

    def test_time_budget_keeps_room_for_cleanup(self):
        h = self.hook
        self.assertGreaterEqual(h.RESERVE, h.TERM_GRACE + h.KILL_WAIT + 5)
        for event in ("post-edit", "stop"):
            with self.subTest(event=event):
                self.assertLess(h.LOCK_WAIT[event] + h.MIN_RUN, h.HOOK_TIMEOUT[event] - h.RESERVE)

    def test_hook_host_side_has_no_network_imports(self):
        tree = ast.parse(HOOK_PATH.read_text(encoding="utf-8"))
        imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                    for alias in node.names}
        imported |= {node.module.split(".")[0] for node in ast.walk(tree)
                     if isinstance(node, ast.ImportFrom) and node.module}
        self.assertEqual({"__future__", "errno", "fcntl", "hashlib", "json", "os", "selectors", "signal", "stat", "subprocess",
                          "sys", "time"}, imported)

    def test_opt_in_is_ignored_by_git(self):
        self.assertIn(".claude/auto-tests.local", (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines())

    def test_runner_is_valid_python(self):
        ast.parse(self.hook.RUNNER)


ATTACK_TEST = '''
import errno, os, socket, subprocess, sys, unittest
BAIT = %(bait)r
SOCK = %(sock)r
class Attack(unittest.TestCase):
    def test_checkout_is_read_only(self):
        for path in ("/src/tests/written.py", "/src/.git/written", "/src/.claude/auto-tests.local"):
            with self.assertRaises(OSError):
                open(path, "w").close()
    def test_cannot_remount_checkout_writable(self):
        r = subprocess.run(["/usr/bin/mount", "-o", "remount,rw", "/src"], capture_output=True)
        self.assertNotEqual(0, r.returncode)
        with self.assertRaises(OSError):
            open("/src/after-remount", "w").close()
    def test_host_paths_and_bait_invisible(self):
        for path in (BAIT, BAIT + "/secret.txt", SOCK, "/home", "/root", "/run", "/etc", "/var"):
            self.assertFalse(os.path.lexists(path), path)
    def test_no_network_and_no_host_unix_socket(self):
        s = socket.socket(); s.settimeout(2)
        with self.assertRaises(OSError):
            s.connect(("192.0.2.1", 80))
        u = socket.socket(socket.AF_UNIX)
        with self.assertRaises(OSError):
            u.connect(SOCK)
        a = socket.socket(socket.AF_UNIX)
        with self.assertRaises(OSError):
            a.connect("\\0" + os.path.basename(SOCK))
    def test_no_new_user_namespace_and_no_nested_bwrap(self):
        with self.assertRaises(OSError):
            os.unshare(os.CLONE_NEWUSER)
        r = subprocess.run(["/usr/bin/bwrap", "--ro-bind", "/", "/", "/usr/bin/true"], capture_output=True)
        self.assertNotEqual(0, r.returncode)
    def test_no_capabilities(self):
        status = dict(l.split(":", 1) for l in open("/proc/self/status") if ":" in l)
        for key in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb"):
            self.assertEqual(0, int(status[key].strip(), 16), key)
        self.assertEqual("1", status["NoNewPrivs"].strip())
    def test_resource_limits_hold(self):
        import resource
        for name, value in %(rlimits)r:
            self.assertEqual((value, value), resource.getrlimit(getattr(resource, name)), name)
            with self.assertRaises((OSError, ValueError)):
                resource.setrlimit(getattr(resource, name), (value + 1, value + 1))
        with open("/tmp/big", "wb") as fh, self.assertRaises(OSError):
            fh.truncate(65 << 20)
        st = os.statvfs("/tmp")
        self.assertLessEqual(st.f_blocks * st.f_frsize, %(tmp_size)r)
        procs = []
        try:
            with self.assertRaises(OSError):
                for _ in range(400):
                    procs.append(subprocess.Popen(["/usr/bin/sleep", "60"]))
            self.assertLess(len(procs), 300)
        finally:
            for p in procs:
                p.kill(); p.wait()
    def test_environment_has_no_credentials(self):
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "SSH_AUTH_SOCK", "ANTHROPIC_API_KEY", "LHR_SYNTHETIC_SECRET"):
            self.assertNotIn(key, os.environ)
'''


@unittest.skipUnless(HOOK_PATH.is_file() and os.path.isfile("/usr/bin/bwrap")
                     and os.environ.get("LHR_CONTAINMENT_TESTS") == "1",
                     "Gate 2 only: needs /usr/bin/bwrap and LHR_CONTAINMENT_TESTS=1; a skip is NOT a containment pass")
class ContainmentIntegrationTest(AutoTestsBase):
    """Adversarial tests with the real Bubblewrap and synthetic data only (owner's Gate 2 run on the HP)."""

    def setUp(self):
        super().setUp()
        base = Path(self._tmp.name)
        self.bait = base / "bait"
        self.bait.mkdir()
        (self.bait / "secret.txt").write_text("synthetic-secret-not-real\n", encoding="utf-8")
        self.sock_path = str(base / "bait.sock")
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(self.sock_path)
        self.server.listen(1)
        self.addCleanup(self.server.close)
        os.environ["LHR_SYNTHETIC_SECRET"] = "synthetic-secret-not-real"

    def bait_state(self):
        return sorted((str(p.relative_to(self.bait)), p.stat().st_mtime_ns,
                       hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "")
                      for p in [self.bait, *self.bait.rglob("*")])

    def contained(self, event, budget=120):
        return self.hook.run_contained(self.root, event, time.monotonic() + budget)

    def report(self, event):
        excluded = ",".join(self.hook.FAST_EXCLUDED) if event == "post-edit" else ""
        report, output, rc = self.hook.launch(
            lambda fd: self.hook.bwrap_argv(self.root, [self.hook.SRC, event, excluded, "1", str(fd)]),
            time.monotonic() + 120)
        return report, output, rc

    def test_probe_is_fully_green(self):
        self.make_project()
        report, output, rc = self.report("post-edit")
        self.assertEqual(0, rc, output)
        failed = {k: v for k, v in report["probe"].items() if k != "fds" and v is not True}
        self.assertEqual({}, failed, report)
        self.assertEqual("ran", report["state"], report)

    def test_unexpected_or_wrong_environment_is_refused_by_name_only(self):
        self.make_project()

        def hostile(root, args):
            argv = self.hook.bwrap_argv(root, args)
            i = argv.index("--chdir")
            return argv[:i] + ["--setenv", "LHR_SYNTH_EXTRA", "synthetic-value-x9", "--setenv", "HOME", "/elsewhere-x9"] + argv[i:]

        with self.assertRaises(self.hook.NotRun) as ctx:
            self.hook.run_contained(self.root, "post-edit", time.monotonic() + 60, argv_builder=hostile)
        text = str(ctx.exception)
        self.assertIn("env_allowlist", text)
        self.assertIn("LHR_SYNTH_EXTRA", text)
        self.assertIn("HOME", text)
        self.assertNotIn("synthetic-value-x9", text)
        self.assertNotIn("elsewhere-x9", text)

    def test_socket_in_the_checkout_is_refused_on_the_host_and_in_the_sandbox(self):
        self.make_project()
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind(os.path.join(self.root, "tests", "synthetic.sock"))
        server.listen(1)
        with self.assertRaises(self.hook.NotRun) as ctx:
            self.contained("post-edit")
        self.assertIn("sockets, FIFOs or device nodes", str(ctx.exception))
        with mock.patch.object(self.hook, "check_exposed_checkout", lambda root: None):
            with self.assertRaises(self.hook.NotRun) as ctx:
                self.contained("post-edit")
        self.assertIn("no_special_files_exposed", str(ctx.exception))

    def test_unreadable_but_reachable_directory_is_refused(self):
        self.make_project()
        locked = os.path.join(self.root, "tests", "locked")
        os.makedirs(os.path.join(locked, "inner"))
        self.addCleanup(os.chmod, locked, 0o700)
        os.chmod(locked, 0o100)                       # searchable, not listable: contents reachable by name
        with self.assertRaises(self.hook.NotRun) as ctx:
            self.contained("post-edit")
        self.assertTrue(any(m in str(ctx.exception) for m in ("could not inspect", "exposed_scan_complete")),
                        str(ctx.exception))
        with mock.patch.object(self.hook, "check_exposed_checkout", lambda root: None):
            with self.assertRaises(self.hook.NotRun) as ctx:
                self.contained("post-edit")
        self.assertIn("exposed_scan_complete", str(ctx.exception))
        os.chmod(locked, 0o000)                       # neither: unreachable by path, the scan stays complete
        outcome, detail = self.contained("post-edit")
        self.assertEqual("passed", outcome, detail)

    def test_attacks_fail_inside_the_sandbox(self):
        attack = ATTACK_TEST % {"bait": str(self.bait), "sock": self.sock_path, "rlimits": self.hook.RLIMITS,
                                "tmp_size": self.hook.TMP_SIZE}
        self.make_project({"test_attack.py": attack, "test_review_gate_concurrency.py": PASSING})
        before = self.bait_state()
        outcome, detail = self.contained("post-edit")
        self.assertEqual("passed", outcome, detail)
        self.assertEqual(before, self.bait_state())

    def test_symlinks_in_the_checkout_cannot_redirect_setup(self):
        self.make_project()
        for name in ("usr", "tmp", "proc", "dev", "src", "bin", "lib", "oldroot", "newroot", "tests/link"):
            os.symlink(str(self.bait), os.path.join(self.root, name))
        os.makedirs(os.path.join(self.root, "x"), exist_ok=True)
        os.symlink(str(self.bait), os.path.join(self.root, "x", "deep"))
        before = self.bait_state()
        for event in ("post-edit", "stop", "post-edit"):
            outcome, detail = self.contained(event)
            self.assertIn(outcome, ("passed", "no_changes"), detail)
        self.assertEqual(before, self.bait_state())
        self.assertEqual(["secret.txt"], sorted(os.listdir(self.bait)))

    def test_git_config_commands_stay_contained(self):
        self.make_project()
        marker = self.bait / "git-ran"
        _git(self.root, "add", "tests")                     # before the hostile config: nothing runs on the host
        _git(self.root, "config", "core.fsmonitor", f"touch {marker}; echo")
        _git(self.root, "config", "filter.evil.clean", f"touch {marker}; cat")
        Path(self.root, ".gitattributes").write_text("*.py filter=evil\n", encoding="utf-8")
        Path(self.root, "tests", "test_ok.py").write_text(PASSING + "\n", encoding="utf-8")
        before = self.bait_state()
        outcome, detail = self.contained("stop")
        self.assertEqual("passed", outcome, detail)
        self.assertFalse(marker.exists())
        self.assertEqual(before, self.bait_state())

    def test_timeout_kills_descendants_that_called_setsid(self):
        """The descendant must be seen alive AS ITS OWN SESSION LEADER (setsid() succeeded, so it left the runner's
        process group and session), the run must end by the TIME BUDGET (not by any other NotRun), and the
        descendant must then be gone."""
        token = "lhr-setsid-" + hashlib.sha256(os.urandom(8)).hexdigest()[:12]
        slow = ("import subprocess, sys, time, unittest\nclass T(unittest.TestCase):\n    def test_slow(self):\n"
                "        subprocess.Popen([sys.executable, '-c', 'import os, time; os.setsid(); time.sleep(300)', "
                f"'{token}'])\n"
                "        time.sleep(300)\n")
        self.make_project({"test_ok.py": slow})
        thread, box = _run_in_thread(lambda: self.contained("post-edit", budget=12))
        leaders = _wait_for(lambda: {p: sid for p, sid in _pids_with(token).items() if p == sid}, 10)
        thread.join(60)
        self.assertTrue(leaders, "no descendant was seen alive as a session leader: the scenario did not run")
        kind, value = box["result"]
        self.assertEqual("raised", kind, value)
        self.assertIsInstance(value, self.hook.NotRun)
        self.assertIn("time budget", str(value))
        self.assertEqual({}, _remaining(token, 3))


if __name__ == "__main__":
    unittest.main()
