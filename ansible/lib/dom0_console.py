"""Check the private dom0 console hashes before Ansible reads them.

provision-box gives ~/private/klokast/dom0-console.yml to Ansible with -e @,
and Ansible renders a template in any value of such a file. The file is
retained controller data (doc/threat-model.md#controller-compromise), so it
may hold only box names and SHA-512 crypt hashes, which cannot hold a template.
"""
import re
import sys
from pathlib import Path

import yaml

KEY = 'dom0_console_password_hashes'
BOX = re.compile('[a-z][a-z0-9-]{0,30}')
SHA512_CRYPT = re.compile(r'\$6\$(rounds=[0-9]{4,9}\$)?[./0-9A-Za-z]{1,16}\$[./0-9A-Za-z]{86}')


def check(path):
    """Return the hashes of PATH; an error names the file and the rule, never a value."""
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise RuntimeError(str(path) + ' must be a regular file that only its owner can read')
    try:
        value = yaml.safe_load(path.read_text())
    except yaml.YAMLError as error:
        mark = getattr(error, 'problem_mark', None)
        where = ' at line %d, column %d' % (mark.line + 1, mark.column + 1) if mark else ''
        raise RuntimeError(str(path) + ': invalid YAML' + where + ': ' +
                           (getattr(error, 'problem', None) or type(error).__name__)) from None
    if not isinstance(value, dict) or set(value) != {KEY} or not isinstance(value[KEY], dict):
        raise RuntimeError(str(path) + ' must hold only ' + KEY + ', a mapping of box names to $6$ hashes')
    for box, hashed in value[KEY].items():
        if not isinstance(box, str) or not BOX.fullmatch(box):
            raise RuntimeError(str(path) + ': a key of ' + KEY + ' is not a box name')
        if not isinstance(hashed, str) or not SHA512_CRYPT.fullmatch(hashed):
            raise RuntimeError(str(path) + ': the console hash of ' + box + ' is not SHA-512 crypt ($6$)')
    return value[KEY]


if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit('usage: dom0_console.py FILE')
    try:
        check(sys.argv[1])
    except (RuntimeError, OSError) as error:
        raise SystemExit('dom0 console vars: ' + str(error))
