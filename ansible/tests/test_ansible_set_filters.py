"""A Jinja set filter returns its items in no fixed order (ansible-core 2.22)."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[2]
# A set filter result compared with a list: the comparison passes or fails by chance.
UNORDERED = re.compile(r'(?:difference|intersect|union|symmetric_difference)\([^()]*\)\s*\)?\s*(?:==|!=)')


class SetFilterOrderTest(unittest.TestCase):
    def test_a_set_filter_result_is_sorted_before_a_list_comparison(self):
        found = []
        for path in sorted(list((ROOT / 'ansible').rglob('*.yml')) + list((ROOT / 'apps').rglob('*.yml'))):
            for number, line in enumerate(path.read_text(encoding='utf-8', errors='replace').splitlines(), 1):
                if UNORDERED.search(line):
                    found.append('%s:%d' % (path.relative_to(ROOT), number))
        self.assertEqual(found, [], 'add "| sort" after the set filter')

    def test_the_pattern_finds_the_defect(self):
        self.assertTrue(UNORDERED.search("(x | list | sort | difference(['a'])) == ['b', 'c']"))
        self.assertFalse(UNORDERED.search("(x | list | difference(['a']) | sort) == ['b', 'c']"))


if __name__ == '__main__':
    unittest.main()
