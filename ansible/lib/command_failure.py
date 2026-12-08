"""Name the native cause of a failed command in a Platform error.

Platform errors keep the native error text of the command that failed. When the
text can contain a secret value, pass that value: each copy becomes
[redacted], and the rest of the text stays. See AGENTS.md#clear-errors.
"""
from pathlib import Path
import subprocess
import traceback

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


def exception(error):
    """Return the text of an exception for an error message.

    A KeyError or a TypeError names no record or step: its text is only a key
    or a type. For these, the text also gives the exception type and the code
    line that raised it, so that the reader can find the record.
    """
    text = str(error) or 'no message'
    if not isinstance(error, (KeyError, TypeError)):
        return text
    text = type(error).__name__ + ' ' + text
    frames = traceback.extract_tb(error.__traceback__)
    if frames:
        text += ' at ' + Path(frames[-1].filename).name + ':' + str(frames[-1].lineno) + ' in ' + frames[-1].name
    return text
