"""Router includes come only from complete resource compiler output."""
import copy
import unittest

import router_release_fixtures  # noqa: F401 - adds ansible/lib to the import path
import router_updates as r
from platform_updates import UpdateError


class RouterIncludeTests(unittest.TestCase):
    def test_include_inputs_come_from_complete_compiler_output(self):
        row = {'node': 'boxa', 'host_role': 'router', 'kind': 'router-forward',
               'filename': 'aabbcc.nft', 'content': '# rendered rule\n'}
        compiled = {'compiler': 'platform-resources', 'registry_sha512': 'a' * 128,
                    'box_configs': {'boxa': {}}, 'app_resource_effective_files': [row]}
        value = r.rendered_includes(compiled, 'boxa')
        self.assertEqual(value['/etc/klokast/app-resources/router-forward.d/aabbcc.nft'],
                         row['content'])
        self.assertEqual(len(value), 4)
        self.assertIn('/etc/klokast/app-resources/lan-print-input.nft', value)
        self.assertIn('/etc/klokast/app-resources/lan-print-nat.nft', value)
        for mutation in (lambda c: c.pop('app_resource_effective_files'),
                         lambda c: c['box_configs'].clear(),
                         lambda c: c['app_resource_effective_files'].append(copy.deepcopy(row)),
                         lambda c: c['app_resource_effective_files'][0].update(filename='../escape.nft'),
                         lambda c: c['app_resource_effective_files'][0].update(kind='vm-input')):
            changed = copy.deepcopy(compiled)
            mutation(changed)
            with self.assertRaises(UpdateError):
                r.rendered_includes(changed, 'boxa')
