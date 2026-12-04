"""Platform errors keep the native error text; see AGENTS.md#clear-errors.

A function that captures the error text of a command, or sends it to
/dev/null, and then raises an error must put that text in the error.
"""
import ast
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
# Names that show the error text read: the stream itself, or a helper that formats it.
READERS = {'stderr', 'detail', 'native_error', 'failure'}


def sources():
    yield from sorted((REPO / 'ansible/lib').glob('*.py'))
    for path in sorted((REPO / 'ansible/bin').iterdir()):
        head = path.read_bytes()[:64] if path.is_file() else b''
        if head.startswith(b'#!') and b'python' in head.split(b'\n', 1)[0]:
            yield path


def keyword(call, name):
    return next((k.value for k in call.keywords if k.arg == name), None)


def hidden_errors(tree):
    for function in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        nodes = list(ast.walk(function))
        names = {n.attr for n in nodes if isinstance(n, ast.Attribute)} | {n.id for n in nodes if isinstance(n, ast.Name)}
        raises = any(isinstance(n, ast.Raise) for n in nodes)
        for call in nodes:
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == 'run' and
                    isinstance(call.func.value, ast.Name) and call.func.value.id == 'subprocess'):
                continue
            captured = getattr(keyword(call, 'capture_output'), 'value', None) is True
            checked = getattr(keyword(call, 'check'), 'value', None) is True
            dropped = getattr(keyword(call, 'stderr'), 'attr', None) == 'DEVNULL'
            if (dropped and raises) or (captured and (raises or checked) and not READERS & names):
                yield call.lineno, function.name


class ClearErrors(unittest.TestCase):
    def test_no_error_drops_the_native_error_text(self):
        found = ['%s:%d %s' % (path.relative_to(REPO), line, name)
                 for path in sources() for line, name in hidden_errors(ast.parse(path.read_text()))]
        self.assertEqual(found, [], 'put the error text of the command in the raised error, with '
                                    'ansible/lib/command_failure.py; see AGENTS.md#clear-errors')

    def test_the_check_finds_a_dropped_error(self):
        tree = ast.parse('def f():\n    r = subprocess.run(["x"], capture_output=True)\n'
                         '    if r.returncode: raise RuntimeError("x failed")\n')
        self.assertEqual(list(hidden_errors(tree)), [(2, 'f')])
        tree = ast.parse('def f():\n    r = subprocess.run(["x"], stderr=subprocess.DEVNULL)\n'
                         '    if r.returncode: raise RuntimeError("x failed: " + str(r.stderr))\n')
        self.assertEqual(list(hidden_errors(tree)), [(2, 'f')])


if __name__ == '__main__':
    unittest.main()
