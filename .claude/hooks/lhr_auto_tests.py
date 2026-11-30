#!/usr/bin/env python3
"""Automatic tests for Claude Code sessions in this repository (PostToolUse and Stop). Standard library only.

OFF by default. The tests run only when ALL of the following hold; otherwise nothing runs:

* the hook input says ``permission_mode == "auto"``;
* the owner created the opt-in file ``.claude/auto-tests.local`` (untracked, regular file, owned by the
  current user, not writable by others) with exactly the two lines of ``OPT_IN_LINES``. This is a local
  operational authorisation, not proof of who created the file: the agent and the owner can share a uid,
  and the guard on ``.claude/`` is a guardrail, not an operating-system barrier;
* the code runs inside Bubblewrap (``/usr/bin/bwrap``, never looked up in PATH) and a probe inside the
  sandbox confirms the containment before any test starts. There is no fallback to unisolated execution.

Sandbox (see ``bwrap_argv``): a fresh tmpfs root with fixed, validated mount points only; ``/usr``
read-only; the checkout read-only at ``/src``; private ``/proc``, ``/dev`` and ``/tmp``; user, PID, network,
IPC and UTS namespaces; no new user namespaces inside; all capabilities dropped; environment cleared and
rebuilt from an allowlist (names AND values checked inside); stdin from /dev/null; only fds 0-2 and the report
pipe are inherited; /tmp is a size-limited tmpfs; the runner sets hard PER-PROCESS resource limits before any test
code runs (aggregate memory is not capped; see RLIMITS).
The checkout and /usr must contain no sockets, FIFOs or device nodes and no nested mounts (checked on the host for
the checkout and again inside the sandbox for /src and /usr): a read-only mount does not stop connect() to a socket.

CVE-2026-87766 (bubblewrap, symlink traversal through /oldroot while the sandbox is being set up) is
fixed upstream in 0.12.0 but the fix was reverted in Ubuntu 24.04 (0.9.0-1ubuntu0.3). It is NOT fixed
here. The mitigation is by design and is checked by ``validate_layout``: every mount destination is a
fixed absolute path directly under the fresh tmpfs root, nothing is ever created beneath a tree mounted
from the host, and no destination comes from content that the code under test controls.

PostToolUse (``post-edit``): after Edit/Write/MultiEdit on a ``.py`` file in ``linux_health_reporter/`` or
``tests/``, runs the fast suite (everything except ``FAST_EXCLUDED``). Failing tests: exit 2 with the
tail on stderr (shown to Claude). Tests not run although opted in: ``additionalContext`` saying so.
Stop (``stop``): if ``git status`` (run inside the sandbox) reports changed ``.py`` files or cannot tell,
runs the full suite. Failing tests: ``decision: block`` once (never again while ``stop_hook_active``).
Not run, errors and timeouts: ``systemMessage`` to the user (``onFailure`` does not apply to Stop).
Both hooks share one lock per checkout and a monotonic deadline that keeps time for cleanup.

This is local feedback. It does not replace CI or the owner review gate, and a passing run is not
evidence that the code is safe: the report channel can be written by the code under test.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import selectors
import signal
import stat
import subprocess
import sys
import time

BWRAP = "/usr/bin/bwrap"
OPT_IN_NAME = ".claude/auto-tests.local"
OPT_IN_LINES = ("lhr-auto-tests v1", "containment=isolated")
CHILD_MARK = "LHR_AUTO_TESTS_CHILD"
# Slow (16 s) review-gate simulation, and the tests of this hook itself (it lives in .claude/, which the guard
# does not let the agent edit). Both run at Stop and in CI.
FAST_EXCLUDED = ("tests.test_review_gate_concurrency", "tests.test_claude_auto_tests")
TRIGGER_DIRS = ("linux_health_reporter/", "tests/")
FILE_TOOLS = ("Edit", "Write", "MultiEdit")
SRC = "/src"
TAIL_LINES = 40
TAIL_CHARS = 4000
OPT_IN_MAX_BYTES = 256

# Time budget (seconds). HOOK_TIMEOUT must equal the "timeout" in .claude/settings.json (a test checks it).
HOOK_TIMEOUT = {"post-edit": 90, "stop": 240}
LOCK_WAIT = {"post-edit": 15.0, "stop": 45.0}
RESERVE = 15.0            # kept free at the end for termination and cleanup
TERM_GRACE = 2.0          # SIGTERM -> SIGKILL
KILL_WAIT = 5.0           # wait after SIGKILL
MIN_RUN = 5.0             # do not start a run with less time than this

# Sandbox layout: (operation, host source or None, destination). Destinations are fixed; see validate_layout.
ALLOWED_DESTS = ("/usr", "/bin", "/lib", "/lib64", "/sbin", "/proc", "/dev", "/tmp", SRC)
MERGED_USR = (("/bin", "usr/bin"), ("/lib", "usr/lib"), ("/lib64", "usr/lib64"), ("/sbin", "usr/sbin"))
# PWD: bwrap's --clearenv keeps PWD ("Unset all environment variables, except for PWD and any that are subsequently
# set by --setenv", bwrap(1)); it is set explicitly here so that the expected environment is exact (C-F01).
ENV_ALLOW = (
    ("PATH", "/usr/bin:/bin"), ("HOME", "/tmp"), ("TMPDIR", "/tmp"), ("LANG", "C.UTF-8"), ("PWD", SRC),
    ("PYTHONDONTWRITEBYTECODE", "1"), ("PYTHONNOUSERSITE", "1"), (CHILD_MARK, "1"),
    ("GIT_CONFIG_NOSYSTEM", "1"), ("GIT_OPTIONAL_LOCKS", "0"), ("GIT_TERMINAL_PROMPT", "0"),
)
NAMESPACE_FLAGS = ("--unshare-user", "--unshare-pid", "--unshare-net", "--unshare-ipc", "--unshare-uts")
TMP_SIZE = 256 * 1024 * 1024            # bytes for the sandbox's /tmp (bwrap --size)
OUT_KEEP = 64 * 1024                    # bytes of test output kept (the rest is read and discarded)
REPORT_MAX = 64 * 1024                  # a larger report is invalid
# Hard limits set by the runner inside the sandbox before any test code (capabilities are dropped, so they cannot
# be raised again). NPROC counts the processes of the sandbox's user namespace.
# C2 (C1-R1 C-F03a): these are PER-PROCESS limits, not an aggregate budget. Aggregate memory is NOT capped (that
# would need a cgroup); the bound is practical, not formal: at most NPROC processes, each at most RLIMIT_AS of
# address space, for at most the hook's deadline, at nice 10, with the kernel OOM killer as the backstop.
# Target (ffhp-87, HP EliteBook 640 G10): i5-1335U (12 threads), 16 GB RAM. The suites need about 1 process and
# well under 300 MB (a few short-lived subprocesses in the hook's own tests); 64 processes x 2 GiB is far above
# that need and the tmpfs is 256 MiB. Aggregate CPU is at most 12 threads x the deadline (75 s / 225 s).
RLIMITS = (("RLIMIT_AS", 2 << 30), ("RLIMIT_FSIZE", 64 << 20), ("RLIMIT_NOFILE", 1024), ("RLIMIT_CPU", 300),
           ("RLIMIT_CORE", 0), ("RLIMIT_NPROC", 64))
NICE = 10


class NotRun(Exception):
    """The tests were not run; the message says why. Never a success."""


# ---------------------------------------------------------------- policy (host side, no code under test)

def project_root():
    return os.path.realpath(os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", ".."))


def opt_in_state(root):
    """Return None if there is no opt-in (feature off), else raise NotRun if it is not acceptable."""
    path = os.path.join(root, OPT_IN_NAME)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode):
        raise NotRun(f"{OPT_IN_NAME} is not a regular file (symlinks are refused)")
    if st.st_uid != os.getuid():
        raise NotRun(f"{OPT_IN_NAME} is not owned by the current user")
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise NotRun(f"{OPT_IN_NAME} is writable by group or others")
    if st.st_size > OPT_IN_MAX_BYTES:
        raise NotRun(f"{OPT_IN_NAME} is too large")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "r", encoding="utf-8") as fh:
        lines = tuple(line.strip() for line in fh.read().splitlines() if line.strip())
    if lines != OPT_IN_LINES:
        raise NotRun(f"{OPT_IN_NAME} must contain exactly: {' / '.join(OPT_IN_LINES)} "
                     "(only isolated containment is authorised)")
    return "isolated"


# Shared by the host and the in-sandbox probe (prepended to RUNNER; defined on the host from the same text), so the
# rules tested on the host are the rules applied inside. C2 (C1-R1 C-F04 residual): an incomplete scan is never a
# clean scan. A directory that cannot be listed is acceptable only if it is not searchable (no x permission) for this
# user: then nothing under it can be reached by path either. A listable-but-unsearchable directory (r without x) is
# acceptable for the same reason. Any other error makes the scan incomplete.
SHARED = r'''
import errno as _errno, os as _os, stat as _stat
def scan_special(tops, limit=5):
    """Return (special, incomplete): sockets, FIFOs and device nodes under tops (symlinks not followed), and the
    paths that could not be inspected although they may be reachable."""
    special, incomplete = [], []
    def onerror(exc):
        path = getattr(exc, "filename", None)
        if isinstance(exc, PermissionError) and path and not _os.access(path, _os.X_OK):
            return                                   # not searchable (itself or an ancestor): unreachable by path
        incomplete.append(str(path))
    for top in tops:
        if not _os.path.isdir(top) or _os.path.islink(top):
            incomplete.append(top)
            continue
        for dirpath, dirnames, filenames in _os.walk(top, onerror=onerror, followlinks=False):
            searchable = _os.access(dirpath, _os.X_OK)
            for name in dirnames + filenames:
                path = _os.path.join(dirpath, name)
                try:
                    mode = _os.lstat(path).st_mode
                except PermissionError:
                    if not searchable:
                        continue                     # parent not searchable: entry unreachable by path
                    incomplete.append(path)
                    continue
                except OSError:
                    incomplete.append(path)
                    continue
                if _stat.S_ISSOCK(mode) or _stat.S_ISFIFO(mode) or _stat.S_ISCHR(mode) or _stat.S_ISBLK(mode):
                    special.append(path)
    return special[:limit], incomplete[:limit]
def nested_mounts(tops, mountinfo="/proc/self/mountinfo"):
    """Mount points strictly under any of tops (field 5 of mountinfo, octal escapes decoded). Read errors and
    malformed lines raise: an unreadable mount table is never an empty one."""
    out = []
    with open(mountinfo, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    if not lines:
        raise ValueError("empty mountinfo")
    for line in lines:
        fields = line.split()
        if len(fields) < 5:
            raise ValueError("malformed mountinfo line")
        point = fields[4].encode().decode("unicode_escape")
        if any(point.startswith(top.rstrip("/") + "/") for top in tops):
            out.append(point)
    return out
'''
exec(compile(SHARED, __file__ + ":SHARED", "exec"))   # defines scan_special and nested_mounts on the host


def check_exposed_checkout(root):
    """C-F04: the checkout is exposed read-only at /src, but a read-only mount does not stop connect() to a socket
    or open() of a FIFO, and nested mounts would bring other trees in. Refuse all of them, and refuse when the
    checkout or the mount table cannot be fully inspected."""
    special, incomplete = scan_special([root])
    if incomplete:
        raise NotRun("could not inspect the whole checkout (unreadable but reachable paths): "
                     + ", ".join(os.path.relpath(p, root) if p.startswith(root) else p for p in incomplete))
    if special:
        raise NotRun("the checkout contains sockets, FIFOs or device nodes: "
                     + ", ".join(os.path.relpath(p, root) for p in special))
    try:
        mounts = nested_mounts([root])
    except (OSError, ValueError) as exc:
        raise NotRun(f"cannot read the mount table ({type(exc).__name__})") from None
    if mounts:
        raise NotRun(f"the checkout contains {len(mounts)} nested mount(s)")


def check_mode(payload):
    mode = payload.get("permission_mode")
    if mode != "auto":
        raise NotRun(f"permission_mode is {mode!r}; automatic tests run only in auto mode")


def edit_triggers(payload, root):
    """True if a PostToolUse payload is an edit of a .py file in the package or the tests."""
    if payload.get("tool_name") not in FILE_TOOLS:
        return False
    path = (payload.get("tool_input") or {}).get("file_path")
    if not isinstance(path, str) or not path.endswith(".py") or not os.path.isabs(path):
        return False
    real = os.path.realpath(path)
    if not real.startswith(root + os.sep):
        return False
    rel = os.path.relpath(real, root).replace(os.sep, "/")
    return rel.startswith(TRIGGER_DIRS)


# ---------------------------------------------------------------- sandbox layout and command

def layout(root):
    ops = [("ro-bind", "/usr", "/usr")]
    for dest, target in MERGED_USR:
        if os.path.islink(dest) and os.readlink(dest).lstrip("/") == target:
            ops.append(("symlink", target, dest))
    ops += [("proc", None, "/proc"), ("dev", None, "/dev"), ("tmpfs", None, "/tmp"), ("ro-bind", root, SRC)]
    return ops


def validate_layout(ops, root):
    """CVE-2026-87766 mitigation and minimal root. Raise NotRun on anything unexpected."""
    seen = set()
    for op, src, dest in ops:
        if op not in ("ro-bind", "symlink", "proc", "dev", "tmpfs"):
            raise NotRun(f"layout: operation {op!r} is not allowed")
        if dest not in ALLOWED_DESTS or dest in seen:
            raise NotRun(f"layout: destination {dest!r} is not a fixed, unique destination")
        if os.path.dirname(dest) != "/":             # flat: nothing is ever created under another mount
            raise NotRun(f"layout: destination {dest!r} is not directly under the new root")
        seen.add(dest)
        if op == "ro-bind":
            if src is None or not os.path.isabs(src) or os.path.realpath(src) != src or not os.path.isdir(src):
                raise NotRun(f"layout: bind source {src!r} must be an existing absolute real directory")
    if ("ro-bind", root, SRC) not in ops or ("ro-bind", "/usr", "/usr") not in ops:
        raise NotRun("layout: the checkout and /usr must both be bound read-only")
    if root in ("/", "/usr") or root.startswith("/usr/"):
        raise NotRun(f"layout: unexpected checkout location {root!r}")
    return ops


def usr_program(path):
    """Resolve a program on the host and require it to live under /usr, the only system tree in the sandbox
    (for example /usr/bin/python3 may point through /etc/alternatives, which the sandbox does not have)."""
    real = os.path.realpath(path)
    if not real.startswith("/usr/") or not os.path.isfile(real) or not os.access(real, os.X_OK):
        raise NotRun(f"containment unavailable: {path} resolves to {real}, outside /usr or not executable")
    return real


def bwrap_argv(root, runner_args):
    ops = validate_layout(layout(root), root)
    argv = [BWRAP, *NAMESPACE_FLAGS, "--disable-userns", "--cap-drop", "ALL",
            "--die-with-parent", "--new-session", "--clearenv"]
    for key, value in ENV_ALLOW:
        argv += ["--setenv", key, value]
    for op, src, dest in ops:
        if op == "ro-bind":
            argv += ["--ro-bind", src, dest]
        elif op == "symlink":
            argv += ["--symlink", src, dest]
        elif op == "tmpfs":
            argv += ["--size", str(TMP_SIZE), "--tmpfs", dest]
        else:
            argv += [f"--{op}", dest]
    argv += ["--chdir", SRC, usr_program("/usr/bin/python3"), "-I", "-B", "-c", RUNNER, *runner_args,
             usr_program("/usr/bin/git")]
    return argv


def check_bwrap():
    try:
        st = os.stat(BWRAP)
    except OSError as exc:
        raise NotRun(f"containment unavailable: {BWRAP} not found ({exc.strerror})") from None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise NotRun(f"containment unavailable: {BWRAP} is not a root-owned, non-writable regular file")
    if st.st_mode & stat.S_ISUID:
        raise NotRun(f"containment refused: {BWRAP} is setuid; this hook expects the unprivileged mode")


# ---------------------------------------------------------------- runner (inside the sandbox)

RUNNER = r'''
import errno, json, os, resource, socket, stat, subprocess, sys, unittest
root, event, excluded, need_git, rfd, gitbin = sys.argv[1], sys.argv[2], [m for m in sys.argv[3].split(",") if m], sys.argv[4] == "1", int(sys.argv[5]), sys.argv[6]
rep = {"v": 1, "event": event}
out = os.fdopen(rfd, "w")
limits_ok = True
if root == "/src":                       # only inside the sandbox (where NPROC counts the sandbox's own processes)
    for name, value in %(rlimits)r:
        try:
            resource.setrlimit(getattr(resource, name), (value, value))
        except (OSError, ValueError):
            limits_ok = False
    try:
        os.nice(%(nice)r)
    except OSError:
        pass
def done(**kw):
    rep.update(kw); out.write(json.dumps(rep)); out.flush(); sys.exit(0)
def status(name):
    for line in open("/proc/self/status"):
        if line.startswith(name + ":"):
            return line.split(":", 1)[1].strip()
probe = {}
if root == "/src":
    probe["caps_zero"] = all(int(status(k), 16) == 0 for k in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb"))
    probe["no_new_privs"] = status("NoNewPrivs") == "1"
    try:
        open("/src/.lhr_probe_write", "w").close(); probe["checkout_read_only"] = False
        os.unlink("/src/.lhr_probe_write")
    except OSError as e:
        probe["checkout_read_only"] = e.errno in (errno.EROFS, errno.EACCES)
    probe["minimal_root"] = sorted(os.listdir("/")) == sorted(n for n in ("usr", "bin", "lib", "lib64", "sbin", "proc", "dev", "tmp", "src") if os.path.lexists("/" + n))
    probe["no_host_dirs"] = not any(os.path.lexists(p) for p in ("/home", "/root", "/run", "/var", "/etc", "/mnt", "/media", "/opt", "/srv", "/snap", "/oldroot"))
    ifaces = [l.split(":")[0].strip() for l in open("/proc/net/dev").read().splitlines()[2:]]
    probe["only_loopback"] = ifaces == ["lo"]
    probe["no_unix_sockets_visible"] = len(open("/proc/net/unix").read().splitlines()) <= 1
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM); s.settimeout(2)
    try:
        s.connect(("192.0.2.1", 9)); probe["network_blocked"] = False
    except OSError:
        probe["network_blocked"] = True
    finally:
        s.close()
    r = subprocess.run([sys.executable, "-I", "-c", "import os,sys\ntry:\n os.unshare(os.CLONE_NEWUSER)\nexcept OSError:\n sys.exit(0)\nsys.exit(1)"], stdin=subprocess.DEVNULL, capture_output=True)
    probe["new_userns_blocked"] = r.returncode == 0
    def open_fd(n):
        try:
            os.fstat(n); return True
        except OSError:
            return False
    fds = sorted(n for n in (int(f) for f in os.listdir("/proc/self/fd")) if open_fd(n))  # drops listdir's own fd
    probe["fds"] = fds
    probe["only_expected_fds"] = set(fds) <= {0, 1, 2, rfd}
    expected = dict(%(env)r)
    env_unexpected = sorted(k for k in os.environ if k not in expected)
    env_missing = sorted(k for k in expected if k not in os.environ)
    env_wrong = sorted(k for k in expected if k in os.environ and os.environ[k] != expected[k])
    probe["env_allowlist"] = not (env_unexpected or env_missing or env_wrong)
    if not probe["env_allowlist"]:                      # names only, never values
        rep["env_diag"] = {"unexpected": env_unexpected[:20], "missing": env_missing, "wrong_value": env_wrong}
    probe["resource_limits"] = limits_ok and all(resource.getrlimit(getattr(resource, n)) == (v, v) for n, v in %(rlimits)r)
    specials, incomplete = scan_special(["/src", "/usr"])
    probe["exposed_scan_complete"] = not incomplete
    probe["no_special_files_exposed"] = not specials
    if specials or incomplete:
        rep["exposed_scan"] = {"special": specials, "incomplete": incomplete}
    try:
        nested = nested_mounts(["/src", "/usr"])
        probe["no_nested_mounts"] = not nested
    except (OSError, ValueError):
        nested, probe["no_nested_mounts"] = ["<mount table unreadable>"], False
    if nested:
        rep["nested_mounts"] = nested[:5]
    rep["probe"] = probe
    if not all(v for k, v in probe.items() if k != "fds"):
        done(state="containment_failed")
def git(*args):
    return subprocess.run([gitbin, "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", "-C", root, *args],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
if need_git:
    try:
        t = git("ls-files", "--error-unmatch", "--", ".claude/auto-tests.local")
        if t.returncode == 0:
            done(state="optin_tracked")
        if t.returncode != 1:
            done(state="optin_unknown", git_rc=t.returncode)
    except Exception as e:
        done(state="optin_unknown", git_error=type(e).__name__)
if event == "stop":
    try:
        g = git("status", "--porcelain", "--", "*.py")
        rep["git"] = {"rc": g.returncode, "changed": len(g.stdout.splitlines())}
        if g.returncode == 0 and not g.stdout.strip():
            done(state="no_changes")
    except Exception as e:
        rep["git"] = {"error": type(e).__name__}
sys.path.insert(0, root)
loader = unittest.TestLoader()
try:
    suite = loader.discover(os.path.join(root, "tests"), top_level_dir=root)
except Exception as e:
    done(state="discovery_error", error=type(e).__name__)
def flat(s):
    for t in s:
        if isinstance(t, unittest.TestSuite):
            yield from flat(t)
        else:
            yield t
tests = list(flat(suite))
found = {t.__class__.__module__ for t in tests}
missing = [m for m in excluded if m not in found]
if missing:
    done(state="exclusion_stale", missing=missing)
kept = [t for t in tests if t.__class__.__module__ not in excluded]
broken = [t.id() for t in kept if t.__class__.__name__ in ("_FailedTest", "ModuleImportFailure")]
if loader.errors or broken:
    done(state="discovery_error", errors=len(loader.errors), broken=broken[:5])
if not kept:
    done(state="empty_suite")
result = unittest.TextTestRunner(stream=sys.stderr, verbosity=1).run(unittest.TestSuite(kept))
executed = result.testsRun - len(result.skipped)
done(state="ran", tests_run=result.testsRun, executed=executed, failures=len(result.failures),
     errors=len(result.errors), skipped=len(result.skipped), ok=result.wasSuccessful() and executed > 0)
''' % {"env": list(ENV_ALLOW), "rlimits": RLIMITS, "nice": NICE}
RUNNER = SHARED + RUNNER


# ---------------------------------------------------------------- execution (host side)

def lock_path(root):
    base = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    return os.path.join(base, "lhr-auto-tests-" + hashlib.sha256(root.encode()).hexdigest()[:16] + ".lock")


def acquire_lock(root, deadline, wait):
    path = lock_path(root)
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        raise NotRun(f"cannot open the lock file {path} ({exc.strerror})") from None
    st = os.fstat(fd)
    if st.st_uid != os.getuid() or not stat.S_ISREG(st.st_mode):
        os.close(fd)
        raise NotRun(f"lock file {path} is not a regular file owned by the current user")
    limit = min(time.monotonic() + wait, deadline - MIN_RUN)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EACCES):
                os.close(fd)
                raise
        if time.monotonic() >= limit:
            os.close(fd)
            raise NotRun("another automatic test run is in progress for this checkout")
        time.sleep(0.2)


def terminate(proc):
    """Kill the sandbox. bwrap runs in its own session; --die-with-parent and the PID namespace take every
    process inside with it, including processes that called setsid()."""
    for sig, wait in ((signal.SIGTERM, TERM_GRACE), (signal.SIGKILL, KILL_WAIT)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue
    raise NotRun("the sandbox did not terminate after SIGKILL")


def launch(argv_for_fd, deadline):
    """Run the command with a report pipe; argv_for_fd(fd) builds the argv for the pipe's write end, the only
    descriptor passed besides 0-2 (close_fds). Output and report are read concurrently under the same deadline:
    at most OUT_KEEP bytes of output are kept (the rest is drained and discarded) and a report larger than
    REPORT_MAX is invalid. Returns (report or None, output tail text, returncode)."""
    r, w = os.pipe()
    try:
        proc = subprocess.Popen(argv_for_fd(w), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, pass_fds=(w,), close_fds=True, start_new_session=True,
                                env={"PATH": "/usr/bin:/bin"})
    except BaseException:
        os.close(r)
        raise
    finally:
        os.close(w)
    out, raw, too_big = bytearray(), bytearray(), False
    sel = None
    try:
        sel = selectors.DefaultSelector()
        sel.register(proc.stdout, selectors.EVENT_READ, "out")
        sel.register(r, selectors.EVENT_READ, "report")
        while sel.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                terminate(proc)
                raise NotRun("the tests exceeded the time budget; the sandbox was killed")
            for key, _ in sel.select(timeout=min(remaining, 1.0)):
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    sel.unregister(key.fileobj)
                elif key.data == "out":
                    out += chunk
                    del out[:-OUT_KEEP]
                elif len(raw) + len(chunk) > REPORT_MAX:
                    too_big = True
                else:
                    raw += chunk
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            terminate(proc)
            raise NotRun("the tests exceeded the time budget; the sandbox was killed") from None
    except BaseException:
        if proc.poll() is None:                       # C2 (C-F03b): any exceptional exit kills the sandbox
            terminate(proc)
        raise
    finally:
        if sel is not None:
            sel.close()
        proc.stdout.close()
        os.close(r)
    report = None
    if raw and not too_big:
        try:
            report = json.loads(raw.decode("utf-8"))
        except ValueError:
            report = None
    return report, out.decode("utf-8", "replace"), proc.returncode


def tail(text):
    lines = text.rstrip().splitlines()[-TAIL_LINES:]
    return "\n".join(lines)[-TAIL_CHARS:]


def manual_command(event):
    if event == "post-edit":
        return ("PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests (the automatic fast set "
                "excludes " + ", ".join(FAST_EXCLUDED) + ")")
    return "PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests"


def run_contained(root, event, deadline, launcher=None, argv_builder=None):
    """Run the suite for event inside the sandbox. Returns ("passed"|"failed", detail) or raises NotRun."""
    excluded = ",".join(FAST_EXCLUDED) if event == "post-edit" else ""
    if launcher is None:                              # production: always Bubblewrap
        check_bwrap()
        build = argv_builder or bwrap_argv
        argv_for_fd = lambda fd: build(root, [SRC, event, excluded, "1", str(fd)])  # noqa: E731
        launcher = launch
    else:                                             # tests only: injected fake sandbox, no isolation
        argv_for_fd = lambda fd: [sys.executable, "-I", "-B", "-c", RUNNER, root, event, excluded, "1", str(fd),  # noqa: E731
                                  "git"]
    check_exposed_checkout(root)
    if deadline - time.monotonic() < MIN_RUN:
        raise NotRun("not enough time left before the hook timeout")
    report, output, rc = launcher(argv_for_fd, deadline)
    if not isinstance(report, dict):
        raise NotRun(f"no valid report from the sandbox (exit {rc}): {tail(output)[-500:]}")
    state = report.get("state")
    if state == "containment_failed":
        bad = sorted(k for k, v in report.get("probe", {}).items() if k != "fds" and not v)
        diag = report.get("env_diag")
        extra = f" (environment names: {json.dumps(diag)})" if diag else ""
        raise NotRun("containment not verified inside the sandbox: " + ", ".join(bad) + extra)
    if state == "no_changes":
        return "no_changes", ""
    if state == "optin_tracked":
        raise NotRun(f"{OPT_IN_NAME} is tracked by git; it must stay local and untracked")
    if state == "optin_unknown":
        raise NotRun(f"git could not tell whether {OPT_IN_NAME} is tracked")
    if state in ("discovery_error", "empty_suite", "exclusion_stale"):
        return "failed", f"test discovery problem ({state}): {json.dumps(report)[:500]}\n{tail(output)}"
    if state != "ran":
        raise NotRun(f"unexpected report state {state!r}")
    executed = report.get("executed", 0)
    if rc == 0 and report.get("ok") is True and isinstance(executed, int) and executed > 0 \
            and report.get("failures") == 0 and report.get("errors") == 0:
        return "passed", f"{executed} tests executed and passed ({report.get('skipped', 0)} skipped)"
    if report.get("failures") == 0 and report.get("errors") == 0 and not executed:
        return "failed", f"no test was actually executed (all {report.get('skipped', 0)} skipped): not a pass"
    return "failed", tail(output)


def emit(obj):
    sys.stdout.write(json.dumps(obj))
    sys.stdout.flush()


def main(argv=None, stdin=None, launcher=None, root=None):
    event = (argv if argv is not None else sys.argv[1:] or [""])[0]
    if event not in HOOK_TIMEOUT:
        sys.stderr.write("lhr_auto_tests: unknown event\n")
        return 2
    deadline = time.monotonic() + HOOK_TIMEOUT[event] - RESERVE
    stop_active = False
    try:
        if os.environ.get(CHILD_MARK):
            raise NotRun("anti-recursion: already inside an automatic test run")
        payload = json.loads((stdin if stdin is not None else sys.stdin).read() or "{}")
        stop_active = bool(payload.get("stop_hook_active"))
        root = root or project_root()
        try:
            opted, opt_error = opt_in_state(root), None
        except NotRun as exc:
            opted, opt_error = "invalid", exc
        if opted is None:
            return 0                                  # feature off: inert, says nothing, claims nothing
        if event == "post-edit" and not edit_triggers(payload, root):
            return 0                                  # not a relevant edit
        if opt_error is not None:
            raise opt_error
        check_mode(payload)
        lock = acquire_lock(root, deadline, LOCK_WAIT[event])
        try:
            outcome, detail = run_contained(root, event, deadline, launcher=launcher)
        finally:
            os.close(lock)
    except NotRun as exc:
        return not_run(event, str(exc))
    except Exception as exc:                          # internal error: never silent, never a pass
        return not_run(event, f"hook error ({type(exc).__name__}): {exc}"[:500], error=True)
    if outcome in ("passed", "no_changes"):
        return 0
    if event == "post-edit":
        sys.stderr.write("Automatic fast test suite FAILED after this edit (sandboxed; full suite runs at Stop "
                         "and in CI):\n" + detail + "\n")
        return 2
    if stop_active:
        emit({"systemMessage": "Automatic full test suite still FAILING; not blocking again.\n" + detail})
        return 0
    emit({"decision": "block", "reason": "The full test suite is failing (sandboxed run). Fix it or say so "
          "explicitly before finishing:\n" + detail})
    return 0


def not_run(event, why, error=False):
    text = f"Automatic tests were NOT run: {why}. They are not a pass. Run them manually: {manual_command(event)}"
    if event == "post-edit":
        if error:
            sys.stderr.write(text + "\n")
            return 2
        emit({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}})
        return 0
    emit({"systemMessage": text})
    return 0


if __name__ == "__main__":
    sys.exit(main())
