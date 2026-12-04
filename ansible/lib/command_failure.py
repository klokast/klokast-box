"""Name the native cause of a failed command in a Platform error.

Platform errors keep the native error text of the command that failed. When the
text can contain a secret value, pass that value: each copy becomes
[redacted], and the rest of the text stays. See AGENTS.md#clear-errors.
"""
import subprocess

LINES = 3
LIMIT = 600


def redact(text, secrets=()):
    for value in sorted({str(v) for v in secrets if v}, key=len, reverse=True):
        text = text.replace(value, '[redacted]')
    return ''.join(c if c.isprintable() else '?' for c in text)


def detail(result, secrets=()):
    """Return 'exit status N: LAST LINES' for a completed, failed or timed-out command.

    The last lines of stderr name the cause; a command without stderr text
    gives the last lines of stdout, as ansible-playbook does. Another exception
    gives its own message. Control characters become '?', so that a message
    cannot change the terminal of the reader.
    """
    if isinstance(result, subprocess.TimeoutExpired):
        return 'timed out after %g s' % result.timeout
    if not hasattr(result, 'returncode'):
        return redact(str(result) or type(result).__name__, secrets)[-LIMIT:]
    lines = []
    for stream in (result.stderr, result.stdout):
        if isinstance(stream, bytes):
            stream = stream.decode('utf-8', 'replace')
        lines = [line.strip() for line in (stream or '').splitlines() if line.strip()]
        if lines:
            break
    status = 'exit status ' + str(result.returncode)
    if not lines:
        return status
    return status + ': ' + redact(' | '.join(lines[-LINES:]), secrets)[-LIMIT:]
