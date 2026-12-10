"""A script calls its entrypoint only after the definitions that it uses."""
import ast
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]


def python_scripts():
    for pattern in ('ansible/bin/*', 'ansible/roles/*/files/*', 'apps/*/bin/*', 'klokast-ops/*/bin/*'):
        for path in sorted(ROOT.glob(pattern)):
            if path.is_file() and path.read_bytes()[:64].split(b'\n', 1)[0].endswith((b'python3', b'python')):
                yield path
            elif path.suffix == '.py' and path.is_file():
                yield path


class EntrypointOrder(unittest.TestCase):
    def test_the_main_guard_follows_each_top_level_function_it_can_call(self):
        checked = 0
        for path in python_scripts():
            tree = ast.parse(path.read_text(encoding='utf-8'), str(path))
            defined = set()
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    defined.add(node.name)
                elif (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
                        and isinstance(node.test.left, ast.Name) and node.test.left.id == '__name__'):
                    called = {call.func.id for call in ast.walk(node) if isinstance(call, ast.Call)
                              and isinstance(call.func, ast.Name)}
                    later = {item.name for item in tree.body[tree.body.index(node) + 1:]
                             if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
                    with self.subTest(path=str(path.relative_to(ROOT))):
                        self.assertEqual(sorted((called & later) - defined), [])
                    checked += 1
        self.assertGreater(checked, 10)


if __name__ == '__main__':
    unittest.main()
