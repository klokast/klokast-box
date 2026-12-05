"""Keep preparation inactive and preserve other Alpine asset consumers."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

try:
    from jinja2 import Environment
except ImportError:
    Environment = None
import yaml

REPO = Path(__file__).resolve().parents[2]
ROLES = REPO / 'ansible/roles'


class PreparationTests(unittest.TestCase):
    def test_platform_router_check_uses_current_compiled_intent(self):
        play = yaml.safe_load((REPO / 'ansible/playbooks/72-platform-check-router.yml').read_text())[0]
        self.assertEqual(play['pre_tasks'][0]['ansible.builtin.import_role']['name'], 'router-verification-inputs')
        self.assertEqual(play['tasks'][0]['ansible.builtin.import_role']['name'], 'router-verification')

    def test_router_provisioning_uses_verification_without_live_package_installers(self):
        plays = yaml.safe_load((REPO / 'ansible/playbooks/31-vm-router.yml').read_text())
        roles = {task['ansible.builtin.import_role']['name']
                 for play in plays for task in play.get('tasks',[])
                 if 'ansible.builtin.import_role' in task}
        self.assertEqual(roles, {'router-boot-assignment','router-accepted-health-verification',
                                 'router-accepted-manifest-verification'})
        self.assertNotIn('router-verification-inputs',str(plays))
        self.assertNotIn('apk',str(plays).lower())

    def test_router_rootfs_role_has_only_the_generic_template_path(self):
        tasks = yaml.safe_load((ROLES / 'router-alpine-rootfs/tasks/main.yml').read_text())
        self.assertEqual(tasks[0]['ansible.builtin.include_tasks'],'template.yml')
        self.assertFalse((ROLES / 'router-alpine-rootfs/tasks/legacy.yml').exists())
        self.assertFalse((ROLES / 'router-alpine-rootfs/defaults/main.yml').exists())

    @unittest.skipIf(Environment is None, 'Jinja is supplied by the controller Ansible toolchain')
    def test_render_does_not_queue_handlers_or_change_live_sysctls(self):
        tasks = yaml.safe_load((ROLES / 'router/tasks/render.yml').read_text())
        env = Environment()
        for task in tasks:
            modules = {k for k in task if '.' in k}
            self.assertTrue(modules <= {'ansible.builtin.copy', 'ansible.builtin.template',
                                       'ansible.builtin.file', 'ansible.builtin.stat', 'ansible.posix.sysctl'})
            if 'notify' in task:
                self.assertEqual(env.from_string(task['notify']).render(router_configuration_phase='render'), '[]')
            if 'ansible.posix.sysctl' in task:
                self.assertEqual(env.from_string(task['ansible.posix.sysctl']['reload']).render(router_configuration_phase='render'), 'False')
                self.assertFalse(task['ansible.posix.sysctl'].get('sysctl_set', False))

    def test_every_legacy_mutator_checks_router_assignment_first(self):
        for role in ('router', 'vm-base', 'tailscale-client', 'vm-tailscale-enrollment', 'xen-guest'):
            with self.subTest(role=role):
                tasks = yaml.safe_load((ROLES / role / 'tasks/main.yml').read_text())
                self.assertEqual(tasks[0]['ansible.builtin.include_role']['name'], 'router-boot-assignment')
        first = yaml.safe_load((REPO / 'ansible/playbooks/30-vm-router-alpine-build.yml').read_text())[0]
        self.assertTrue(first['any_errors_fatal'])
        self.assertFalse(any('ansible.builtin.import_role' in task for task in first['tasks']))

    def test_provisioning_rerun_verifies_assignment_then_skips_legacy_work(self):
        plays = yaml.safe_load((REPO / 'ansible/playbooks/31-vm-router.yml').read_text())
        first = plays[0]
        self.assertTrue(first['tasks'][0]['vars']['router_boot_assignment_allow_verify'])
        self.assertIn('router_boot_assignment_present',str(first['tasks'][1]))
        self.assertEqual(plays[-1]['tasks'][0]['ansible.builtin.import_role']['name'],
                         'router-accepted-manifest-verification')
        wrapper = (REPO / 'ansible/bin/provision-box').read_text()
        self.assertIn('provision-router" phase --box "$BOX" --phase prepare',wrapper)
        self.assertIn('provision-router" phase --box "$BOX" --phase accept',wrapper)
        guard = yaml.safe_load((ROLES / 'router-boot-assignment/tasks/main.yml').read_text())
        inspected = next(task for task in guard if task.get('register') == 'router_boot_assignment_records')
        self.assertEqual(inspected['loop'], ['accepted', 'pending', 'installation'])
        first_install = next(task for task in guard if task.get('name') ==
                             'Refuse legacy provisioning during a recorded first installation')
        self.assertIn('router_boot_initial_installation_present',
                      first_install['ansible.builtin.assert']['that'][0])
        verify = next(task for task in guard if task.get('register') == 'router_boot_assignment_verification')
        self.assertEqual(verify['ansible.builtin.command']['argv'][1], 'verify-boot-assignment')
        self.assertFalse(verify['changed_when'])

    @unittest.skipIf(Environment is None, 'Jinja is supplied by the controller Ansible toolchain')
    def test_asset_paths_preserve_shared_defaults_and_allow_router_namespace(self):
        defaults = yaml.safe_load((ROLES / 'alpine-virt-assets/defaults/main.yml').read_text())
        env = Environment()
        shared = {'dom0_xen_images_path': '/mnt/dom0_data/xen',
                  'xen_shared_installer_kernel_path': '/mnt/dom0_data/xen/kernel',
                  'xen_shared_installer_initramfs_path': '/mnt/dom0_data/xen/initramfs',
                  'xen_shared_installer_iso_path': '/mnt/dom0_data/xen/installer.iso'}
        for key, expected in [('alpine_virt_kernel_path', shared['xen_shared_installer_kernel_path']),
                              ('alpine_virt_initramfs_path', shared['xen_shared_installer_initramfs_path']),
                              ('alpine_virt_iso_link_path', shared['xen_shared_installer_iso_path'])]:
            self.assertEqual(env.from_string(defaults[key]).render(**shared), expected)
        for prefix in ('/mnt/dom0_data/xen', '/mnt/dom0_data/router/aaaaaaaa'):
            self.assertEqual(env.from_string(defaults['alpine_virt_modloop_path']).render(alpine_virt_asset_directory=prefix), prefix + '/modloop-virt')
            self.assertEqual(env.from_string(defaults['alpine_virt_package_repo_path']).render(alpine_virt_asset_directory=prefix), prefix + '/alpine-virt-apks')


class LockTests(unittest.TestCase):
    def test_concurrent_installation_refuses_and_nested_shell_reuses_lock(self):
        # Replace only filesystem metadata policy in this unprivileged fixture;
        # exercise the real kernel flock and inherited descriptors.
        source = (REPO / 'ansible/lib/platform-installation-lock.sh').read_text()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'operation.lock').touch(mode=0o660)
            (root / 'operation.lock').chmod(0o660)
            root.chmod(0o755)
            source = source.replace('/var/lib/klokast/updates', str(root))
            source = source.replace("'0:755'", "'" + str(os.getuid()) + ":755'")
            source = source.replace('"0:$(id -g):660:1"', '"' + str(os.getuid()) + ':$(id -g):660:1"')
            script = root / 'lock.sh'
            script.write_text(source)
            env = {k:v for k,v in os.environ.items() if k != 'KLOKAST_INSTALLATION_LOCK_FD'}
            with subprocess.Popen(['sh', '-c', '. "$1"; platform_installation_lock || exit; echo locked; read finish', 'sh', str(script)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env) as held:
                self.assertEqual(held.stdout.readline().strip(), 'locked')
                second = subprocess.run(['sh', '-c', '. "$1"; platform_installation_lock', 'sh', str(script)],
                                        capture_output=True, text=True, env=env, timeout=5)
                self.assertNotEqual(second.returncode, 0)
                self.assertIn('Another VM update', second.stderr)
                held.communicate('done\n', timeout=5)
            nested = subprocess.run(['sh', '-c', '. "$1"; platform_installation_lock || exit; sh -c \' . "$1"; platform_installation_lock \' sh "$1"',
                                     'sh', str(script)], capture_output=True, text=True, env=env, timeout=5)
            self.assertEqual(nested.returncode, 0, nested.stderr)
            forged = subprocess.run(['sh', '-c', '. "$1"; platform_installation_lock', 'sh', str(script)],
                                    capture_output=True, text=True, env={**env, 'KLOKAST_INSTALLATION_LOCK_FD': '9'}, timeout=5)
            self.assertNotEqual(forged.returncode, 0)
            self.assertIn('does not identify', forged.stderr)


if __name__ == '__main__':
    unittest.main()

class CommonRouterResourcePreflightTests(unittest.TestCase):
    @unittest.skipIf(Environment is None, 'Jinja is supplied by the controller Ansible toolchain')
    def test_common_assignment_requires_complete_live_matching_state(self):
        import json
        import re
        tasks = yaml.safe_load((ROLES / 'router-boot-assignment/tasks/main.yml').read_text())
        selected = [t for t in tasks if t['name'] in (
            'Require a complete common router boot assignment',
            'Require the common router to be running without assignment drift')]
        env = Environment()
        env.filters['from_json'] = json.loads
        env.tests['match'] = lambda value, pattern: re.match(pattern, value) is not None
        operation = 'a' * 24
        owner = dict(owner='common-vm', managed=True, boot_ready=True, stage='complete', selection='new', operation_id=operation)
        assignment = dict(stage='complete', selection='accepted', runtime='running', autostart=True,
                          configuration_drift=False, autostart_drift=False, operation_id=operation)
        def accepts(o, a):
            context = dict(router_boot_assignment_verification=dict(stdout=json.dumps(o)),
                           router_common_assignment=dict(stdout=json.dumps(a)))
            return all(env.compile_expression(condition)(**context)
                       for task in selected for condition in task['ansible.builtin.assert']['that'])
        self.assertTrue(accepts(owner, assignment))
        for key, value in [('stage', 'accepted'), ('boot_ready', False), ('managed', False), ('selection', 'old')]:
            self.assertFalse(accepts(dict(owner, **{key:value}), assignment), key)
        for key, value in [('stage','accepted'), ('runtime','stopped'), ('autostart',False),
                           ('configuration_drift',True), ('autostart_drift',True), ('operation_id','b'*24)]:
            self.assertFalse(accepts(owner, dict(assignment, **{key:value})), key)

class ApplicationDHCPTests(unittest.TestCase):
    @unittest.skipIf(Environment is None, 'Jinja is supplied by the controller Ansible toolchain')
    def test_reservations_are_scoped_to_the_selected_application_and_box(self):
        template = (ROLES / 'app-resources/templates/managed-dhcp-hosts.conf.j2').read_text()
        hosts = [dict(node='boxa', app='print-server', mac='02:00:00:00:00:78', address='192.168.150.78', name='boxa-printer'),
                 dict(node='boxb', app='print-server', mac='02:00:00:00:00:79', address='192.168.150.79', name='boxb-printer'),
                 dict(node='boxa', app='music', mac='02:00:00:00:00:80', address='192.168.150.80', name='boxa-audio')]
        rendered = Environment().from_string(template).render(router_managed_dhcp_hosts=hosts, node_name='boxa', item='print-server')
        self.assertEqual([line for line in rendered.splitlines() if line.startswith('dhcp-host=')],
                         ['dhcp-host=02:00:00:00:00:78,192.168.150.78,boxa-printer'])
        plays = yaml.safe_load((REPO / 'ansible/playbooks/80-platform-resources.yml').read_text())
        roles = [task.get('ansible.builtin.import_role', {}).get('name') for task in plays[0]['tasks']]
        self.assertNotIn('router', roles)
        self.assertIn('router-accepted-health-verification', roles)

    @unittest.skipIf(Environment is None, 'Jinja is supplied by the controller Ansible toolchain')
    def test_router_candidate_and_apply_write_the_same_reservation_bytes(self):
        # Ansible templates use trim_blocks and keep the final newline. Different bytes
        # made the first apply after each router replacement rewrite
        # the include and reload dnsmasq.
        import sys
        from unittest.mock import patch
        sys.path.insert(0, str(REPO / 'ansible/lib'))
        import router_updates
        hosts = [dict(node='boxa', app='print-server', mac='02:00:00:00:00:78', address='192.168.150.78', name='boxa-printer'),
                 dict(node='boxa', app='print-server', mac='02:00:00:00:00:7a', address='192.168.150.79', name='boxa-printer-2'),
                 dict(node='boxa', app='', mac='02:00:00:00:00:81', address='192.168.150.81', name='boxa-other')]
        compiled = dict(compiler='platform-resources', registry_sha256='a' * 64, box_configs={'boxa': {}},
                        app_resource_effective_files=[])
        with patch('platform_lan_print.router_files', return_value={}), \
                patch('platform_resource_compiler.router_managed_dhcp_hosts', return_value=hosts):
            candidate = router_updates.rendered_includes(compiled, 'boxa')['/etc/dnsmasq.d/klokast-print-server-devices.conf']
        template = (ROLES / 'app-resources/templates/managed-dhcp-hosts.conf.j2').read_text()
        applied = Environment(trim_blocks=True, keep_trailing_newline=True).from_string(template).render(
            router_managed_dhcp_hosts=hosts, node_name='boxa', item='print-server')
        self.assertEqual(candidate, applied)
