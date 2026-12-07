"""Hold the locks of a guarded controller while its guardian replaces its ops VM or router or updates its dom0.

The guardian holds the nightly run lock and the operation lock of BOX-ops through one
Tailscale SSH session. Thus the owner of the box starts no update work there, and the
guardian waits until the owner work that runs has ended. The locks open when the session
ends, also when the dom0 update reboots the box. See doc/architecture.md#schedule-and-locks.
"""
import contextlib
import os
import select
import subprocess
import time

LOCKS = ('/var/lib/klokast/ops-nightly/run.lock', '/var/lib/klokast/updates/operation.lock')
WAIT_SECONDS = 3 * 3600
# The guardian work of a controller on BOX, as its processes show it. Both remote scripts use it.
GUARDING = r'''
def guarding(box):
    for entry in os.listdir("/proc"):
        if not entry.isdigit(): continue
        try:
            argv = open("/proc/" + entry + "/cmdline", "rb").read().decode(errors="replace").split("\0")
        except OSError:
            continue
        value = lambda flag: [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == flag]
        names = [a.rsplit("/", 1)[-1] for a in argv]
        if box not in value("--box"): continue
        if "ops-controller-nightly" in names and "--guardian" in argv:
            return "its nightly guardian run"
        if "vm-image-update" in names and "worker" in argv and set(value("--role")) & {"ops", "dom0"}:
            return "a kk update " + box + "-" + value("--role")[0] + " job"
    return None
'''
# The process that holds the flock of PATH, from /proc/locks, which also names root processes.
HOLDER = r'''
def holder(path):
    status = os.stat(path)
    key = "%02x:%02x:%d" % (os.major(status.st_dev), os.minor(status.st_dev), status.st_ino)
    with open("/proc/locks") as table:
        # "1: FLOCK ADVISORY WRITE PID MAJOR:MINOR:INODE 0 EOF"; a blocked request has "->" after the number.
        pids = [f[4] for f in map(str.split, table) if len(f) > 5 and f[1] == "FLOCK" and f[5] == key]
    if not pids: return None
    base = "/proc/" + pids[0]
    try:
        argv = open(base + "/cmdline", "rb").read().decode(errors="replace").split("\0")
        stat = open(base + "/stat").read()
        boot = [int(line.split()[1]) for line in open("/proc/stat") if line.startswith("btime ")][0]
    except (OSError, IndexError, ValueError):
        return "process " + pids[0] + " holds " + path
    ticks = int(stat[stat.rindex(")") + 2:].split()[19])
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(boot + ticks // os.sysconf("SC_CLK_TCK")))
    return ("process " + pids[0] + ", started " + started + ", holds " + path + ": " +
            " ".join(a for a in argv if a)[:300])
'''
# The same function names the holder of a lock of this controller.
exec(HOLDER)
# Arguments: the wait bound in seconds, the box of the guardian, then the lock paths.
# A guarded controller that does guardian work on the box of the caller at the same time
# would wait for the locks of the caller, so the script refuses instead of waiting.
# While a lock is busy, the script prints "waiting: " and its holder each time the holder changes.
SCRIPT = r'''set -eu
exec python3 -c '
import fcntl, os, select, sys, time
seconds, caller, paths = int(sys.argv[1]), sys.argv[2], sys.argv[3:]
''' + GUARDING + HOLDER + r'''
deadline = time.monotonic() + seconds
held = []
told = None
for path in paths:
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    while True:
        work = guarding(caller)
        if work:
            sys.stderr.write("this controller updates " + caller + " now (" + work + "), and " + caller +
                             "-ops guards this box; two controllers cannot update each other at the same time. "
                             "Request the update again after that work ends\n")
            raise SystemExit(75)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            # The holder can end between the attempt and the read: then the next attempt takes the lock.
            now = holder(path)
            if now and now != told:
                print("waiting: " + now, flush=True)
                told = now
            if time.monotonic() >= deadline:
                sys.stderr.write("another operation still holds " + path + " after " + str(seconds // 60) + " minutes\n")
                raise SystemExit(75)
            # The caller sends nothing after the script; a readable stdin is its end, for example a cancel.
            if select.select([sys.stdin], [], [], 10)[0]:
                raise SystemExit(75)
    held.append(descriptor)
print("locked", flush=True)
sys.stdin.read()
' "$@"
'''
# Argument: the box. Prints the guardian work of this controller on that box, or "none".
CHECK = r'''set -eu
exec python3 -c '
import os, sys
''' + GUARDING + r'''
print(guarding(sys.argv[1]) or "none")
' "$@"
'''


def guardian_work(view, box):
    """Return the guardian work that the guardian of BOX does on BOX now, or None.

    The owner work of BOX calls it after it took the run lock or the operation lock of its
    controller. A guardian that works on BOX can hold the locks of the ops VM that it
    replaces, not the locks of the new ops VM. A guardian that starts later waits for the
    locks of the caller.
    """
    authority = view['controllers']
    guardian = authority['guardians'].get(box)
    if box not in view['instance']['controllers'] or guardian in (None, authority['local']):
        return None
    process = subprocess.run(['tailscale', 'ssh', 'smith@' + guardian + '-ops', 'sh', '-s', '--', box],
                             input=CHECK, text=True, capture_output=True, timeout=120)
    lines = process.stdout.strip().splitlines()
    if process.returncode or not lines:
        detail = process.stderr.strip()[-300:] or 'exit status ' + str(process.returncode)
        raise RuntimeError(guardian + '-ops did not report its guardian work on ' + box + ': ' + detail)
    return None if lines[-1] == 'none' else guardian + '-ops runs ' + lines[-1]


def lines(process, check):
    """Yield each stdout line of PROCESS, then '' at its end. CHECK runs about once each second without a line.

    The lines are read from the descriptor: a buffered reader could hold a line that select does not see.
    """
    pending = b''
    while True:
        while b'\n' in pending:
            line, pending = pending.split(b'\n', 1)
            yield line.decode(errors='replace').strip()
        if select.select([process.stdout], [], [], 1)[0]:
            chunk = os.read(process.stdout.fileno(), 4096)
            if not chunk:
                yield pending.decode(errors='replace').strip()
                return
            pending += chunk
        elif check:
            check()


@contextlib.contextmanager
def hold(box, caller, check=None, waiting=None):
    """Hold the run lock and the operation lock of BOX-ops for the guardian CALLER.

    CHECK runs about once each second while the locks are not held yet; it can stop the
    wait with an exception, for example a cancel request. WAITING receives each new
    description of the BOX-ops process that holds a lock.
    """
    process = subprocess.Popen(['tailscale', 'ssh', 'smith@' + box + '-ops', 'sh', '-s', '--',
                                str(WAIT_SECONDS), caller, *LOCKS],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        process.stdin.write(SCRIPT)
        process.stdin.flush()
        print('guardian: waiting until ' + box + '-ops has no nightly run and no update operation', flush=True)
        for line in lines(process, check):
            if not line.startswith('waiting: '):
                break
            holder = box + '-ops ' + line.removeprefix('waiting: ')
            print('guardian: ' + holder, flush=True)
            if waiting:
                waiting(holder)
        if line != 'locked':
            process.wait(timeout=60)
            detail = process.stderr.read().strip()[-500:] or 'exit status ' + str(process.returncode)
            raise RuntimeError(box + '-ops did not give its nightly and operation locks: ' + detail)
        print('guardian: holding the nightly and operation locks of ' + box + '-ops', flush=True)
        yield
    finally:
        with contextlib.suppress(OSError, ValueError):
            process.stdin.close()
        try:
            process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
