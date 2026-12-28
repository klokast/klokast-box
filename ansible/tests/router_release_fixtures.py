"""Shared Alpine release fixture; it also adds ansible/lib to the import path."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))


def branch(name, date='2026-01-01'):
    return {'rel_branch': name, 'git_branch': name[1:] + '-stable', 'branch_date': date,
            'eol_date': '2028-01-01', 'arches': ['x86_64'],
            'repos': [{'name': 'main', 'eol_date': '2028-01-01'},
                      {'name': 'community', 'eol_date': '2027-01-01'}],
            'releases': [{'version': name[1:] + '.0', 'date': date}]}
