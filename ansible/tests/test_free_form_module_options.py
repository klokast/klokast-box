"""Free-form shell and command text must not contain module options.

Ansible reads each word `KEY=VALUE` of a free-form `shell`, `command` or
`raw` string as a module option when KEY is one of the options below, and
removes it from the command. For example, a Python line that starts with
`stdin=` in an embedded script becomes the `stdin` option, and the script
loses that line.
"""
import re
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
MODULES = {'shell', 'command', 'raw', 'ansible.builtin.shell', 'ansible.builtin.command', 'ansible.builtin.raw'}
OPTIONS = ('chdir', 'creates', 'removes', 'executable', 'stdin', 'stdin_add_newline', 'strip_empty_ends',
           'expand_argument_vars', 'warn')
WORD = re.compile(r'(?:^|\s)(?:' + '|'.join(OPTIONS) + r')=\S')


def free_form_options(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if key in MODULES and isinstance(value, str):
                for match in WORD.finditer(value):
                    yield key, value[:match.start()].count('\n') + 1
            yield from free_form_options(value)
    elif isinstance(node, list):
        for item in node:
            yield from free_form_options(item)


class FreeFormModuleOptions(unittest.TestCase):
    def test_free_form_text_contains_no_module_option_word(self):
        names = subprocess.run(['git', 'ls-files', '-z', '*.yml', '*.yaml'], cwd=ROOT, capture_output=True,
                               check=True).stdout.decode().split('\0')
        found = []
        for name in filter(None, names):
            path = ROOT / name
            if not path.is_file():
                continue
            try:
                document = yaml.safe_load(path.read_text(encoding='utf-8'))
            except (UnicodeDecodeError, yaml.YAMLError):
                continue
            found += [f'{name}: {module} line {line}' for module, line in free_form_options(document)]
        self.assertEqual(found, [], 'use the cmd/argv form, or keep KEY=VALUE out of the free-form text')

    def test_the_check_finds_an_option_word_in_an_embedded_script(self):
        task = [{'ansible.builtin.shell': "python3 - <<'PY'\nx = f(1,\n      stdin=None)\nPY\n"}]
        self.assertEqual(list(free_form_options(task)), [('ansible.builtin.shell', 3)])


if __name__ == '__main__':
    unittest.main()
