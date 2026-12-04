"""Hold the locks of a guarded controller while its guardian replaces its ops VM or router or updates its dom0.

The guardian holds the nightly run lock and the operation lock of BOX-ops through one
Tailscale SSH session. Thus the owner of the box starts no update work there, and the
guardian waits until the owner work that runs has ended. The locks open when the session
ends, also when the dom0 update reboots the box. See doc/architecture.md#schedule-and-locks.
"""
import contextlib
import select
import subprocess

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
# Arguments: the wait bound in seconds, the box of the guardian, then the lock paths.
# A guarded controller that does guardian work on the box of the caller at the same time
# would wait for the locks of the caller, so the script refuses instead of waiting.
SCRIPT = r'''set -eu
exec python3 -c '
import fcntl, os, select, sys, time
seconds, caller, paths = int(sys.argv[1]), sys.argv[2], sys.argv[3:]
''' + GUARDING + r'''
deadline = time.monotonic() + seconds
held = []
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


@contextlib.contextmanager
def hold(box, caller, check=None):
    """Hold the run lock and the operation lock of BOX-ops for the guardian CALLER.

    CHECK runs about once each second while the locks are not held yet; it can stop the
    wait with an exception, for example a cancel request.
    """
    process = subprocess.Popen(['tailscale', 'ssh', 'smith@' + box + '-ops', 'sh', '-s', '--',
                                str(WAIT_SECONDS), caller, *LOCKS],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        process.stdin.write(SCRIPT)
        process.stdin.flush()
        print('guardian: waiting until ' + box + '-ops has no nightly run and no update operation', flush=True)
        while True:
            ready, _, _ = select.select([process.stdout], [], [], 1)
            if ready:
                break
            if check:
                check()
        if process.stdout.readline().strip() != 'locked':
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
