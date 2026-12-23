"""The boot history: the dom0 recorder, the nightly check, the reader and kk boots."""
import contextlib
import datetime
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ansible/lib'))
sys.path.insert(0, str(ROOT / 'klokast-dev/lib'))
import boot_history  # noqa: E402
import platform_client as client  # noqa: E402
import authority_fixture  # noqa: E402

ROLE = ROOT / 'ansible/roles/dom0-boot-history'
A, B, C = ('%s-0000-4000-8000-000000000000' % (letter * 8) for letter in 'abc')


def load_recorder():
    loader = importlib.machinery.SourceFileLoader('boot_recorder', str(ROLE / 'files/klokast-boot-history'))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader('boot_recorder', loader))
    writes, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try: loader.exec_module(module)
    finally: sys.dont_write_bytecode = writes
    return module


class RecorderFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        self.m = load_recorder()
        self.m.DATA, self.m.ROOT, self.m.PENDING = self.data, self.data / 'history', self.data / 'pending.json'
        self.m.ALIVE = self.m.ROOT / 'alive'
        for target, name, value in ((self.m.os.path, 'ismount', lambda path: True),
                                    (self.m, 'local', lambda: ('boxa-dom0', A))):
            mock = patch.object(target, name, value); mock.start(); self.addCleanup(mock.stop)

    def lines(self, machine='boxa-dom0'):
        path = self.m.ROOT / (machine + '.jsonl')
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def read(self, machine='boxa-dom0'):
        path = self.m.ROOT / (machine + '.jsonl')
        return boot_history.history([machine + ' ' + line for line in path.read_text().splitlines()])[machine]


class Recorder(RecorderFixture):
    def test_one_boot_gives_one_line_that_any_account_can_read(self):
        previous = os.umask(0o077); self.addCleanup(os.umask, previous)
        self.m.start(); self.m.start(); self.m.stop()
        self.assertEqual([(e['event'], e['boot_id']) for e in self.lines()], [('boot', A), ('stop', A)])
        path = self.m.ROOT / 'boxa-dom0.jsonl'
        self.assertEqual((path.stat().st_mode & 0o777, self.m.ROOT.stat().st_mode & 0o777), (0o644, 0o755))
        self.assertIn('stopped_at', self.read()[0])

    def test_the_pending_operation_is_the_direct_evidence_of_the_cause(self):
        self.m.PENDING.write_text(json.dumps({'operation': 'c' * 24, 'reboot_test': True}))
        self.m.start()
        self.assertEqual((self.read()[0]['operation'], self.read()[0]['work']), ('c' * 24, 'reboot'))

    def test_an_unreadable_pending_operation_does_not_hide_the_boot(self):
        for text in ('{', '[]', '{"operation": 5}', '{"operation": "../x"}'):
            with self.subTest(text=text):
                (self.m.ROOT / 'boxa-dom0.jsonl').unlink(missing_ok=True)
                self.m.PENDING.write_text(text); self.m.start()
                self.assertNotIn('operation', self.lines()[0])

    def test_nothing_is_written_to_the_ram_root(self):
        with patch.object(self.m.os.path, 'ismount', lambda path: False):
            with self.assertRaisesRegex(RuntimeError, 'is not mounted'): self.m.start()
        self.assertFalse(self.m.ROOT.exists())

    def test_a_partial_line_of_a_power_loss_hides_no_other_boot(self):
        self.m.ROOT.mkdir(); (self.m.ROOT / 'boxa-dom0.jsonl').write_text('{"event": "bo')
        self.m.start()
        self.assertEqual([boot['boot_id'] for boot in self.read()], [A])

    def test_the_check_adds_only_new_boots(self):
        boots = {'boxa-router': {'boot_id': B, 'booted_at': 1000}}
        self.assertEqual([self.m.observe(boots), self.m.observe(boots)], [1, 0])
        self.assertEqual((self.lines('boxa-router')[0]['at'], self.read('boxa-router')[0]['source']), ('1970-01-01T00:16:40Z', 'check'))

    def test_the_check_corrects_a_wrong_boot_clock_once(self):
        self.m.start()
        at = self.m.seconds(self.lines()[0]['at'])
        observe = lambda booted: self.m.observe({'boxa-dom0': {'boot_id': A, 'booted_at': booted}})
        self.assertEqual([observe(at + 30), observe(at + 500), observe(at + 900)], [0, 1, 0])
        self.assertEqual([(b['at'], b['corrected'], b['source']) for b in self.read()], [(at + 500, True, 'boot')])

    def test_the_check_refuses_another_box_and_invalid_values(self):
        for machine, boot_id, booted in (('boxb-router', B, 1), ('../boxa-router', B, 1), ('boxa-router', 'x', 1), ('boxa-router', B, '1')):
            with self.subTest(machine=machine, boot_id=boot_id), self.assertRaisesRegex(RuntimeError, 'invalid boot'):
                self.m.observe({machine: {'boot_id': boot_id, 'booted_at': booted}})
        self.assertFalse(self.m.ROOT.exists())

    def test_the_service_never_delays_guests_and_records_only_a_machine_stop(self):
        text = (ROLE / 'files/klokast-boot-history.openrc').read_text()
        self.assertIn('need localmount', text)
        self.assertIn('after ntpd xendomains', text)
        self.assertNotIn('before ', text)
        self.assertIn('yesno "${RC_GOINGDOWN:-no}" || return 0', text)
        self.assertNotIn('eend 1', text)

    def booted(self, boot_id, at, **extra):
        """Write an earlier boot of this dom0, then let the current boot be A."""
        self.m.ROOT.mkdir(exist_ok=True)
        with (self.m.ROOT / 'boxa-dom0.jsonl').open('a') as history:
            history.write(json.dumps(dict(event='boot', boot_id=boot_id, at=at, source='boot', **extra)) + '\n')

    def note(self, boot_id, at):
        # The role makes the directory of the ntp user.
        self.m.ALIVE.mkdir(parents=True, exist_ok=True)
        (self.m.ALIVE / 'boxa-dom0.alive').write_text(json.dumps({'boot_id': boot_id, 'at': at}))

    def test_a_boot_without_a_clean_stop_records_the_last_time_that_it_ran(self):
        self.booted(B, '2026-12-07T08:00:00Z'); self.note(B, '2026-12-07T19:38:00Z')
        self.m.start(); self.m.start()
        self.assertEqual([(e['event'], e['boot_id']) for e in self.lines()], [('boot', B), ('unclean-stop', B), ('boot', A)])
        self.assertEqual(self.lines()[1]['at'], '2026-12-07T19:38:00Z')
        self.assertEqual(self.read()[0]['last_alive'], self.m.seconds('2026-12-07T19:38:00Z'))

    def test_the_ntpd_hook_keeps_the_previous_note_until_the_service_records_the_boot(self):
        self.booted(B, '2026-12-07T08:00:00Z'); self.note(B, '2026-12-07T19:38:00Z')
        previous = os.umask(0o077); self.addCleanup(os.umask, previous)
        note = self.m.ALIVE / 'boxa-dom0.alive'
        self.m.main(['stratum'])
        self.assertEqual((json.loads(note.read_text())['boot_id'], [e['event'] for e in self.lines()]), (B, ['boot']))
        self.m.start(); self.m.main(['periodic'])
        self.assertEqual([e['event'] for e in self.lines()], ['boot', 'unclean-stop', 'boot'])
        self.assertEqual(self.lines()[1]['at'], '2026-12-07T19:38:00Z')
        self.assertEqual((json.loads(note.read_text())['boot_id'], note.stat().st_mode & 0o777), (A, 0o644))
        self.assertEqual(sorted(p.name for p in self.m.ALIVE.iterdir()), ['boxa-dom0.alive'])

    def test_the_service_does_not_follow_a_link_that_ntp_put_in_its_directory(self):
        self.booted(B, '2026-12-07T08:00:00Z'); self.m.ALIVE.mkdir()
        secret = self.data / 'secret'; secret.write_text(json.dumps({'boot_id': B, 'at': '2026-12-07T19:38:00Z'}))
        (self.m.ALIVE / 'boxa-dom0.alive').symlink_to(secret)
        self.m.start()
        self.assertEqual(self.lines()[1]['at'], '2026-12-07T08:00:00Z')

    def test_without_a_note_of_that_boot_its_start_is_the_last_known_time(self):
        self.booted(B, '2026-12-07T08:00:00Z'); self.note(C, '2026-12-07T19:38:00Z')
        self.m.start()
        self.assertEqual(self.lines()[1], {'event': 'unclean-stop', 'boot_id': B, 'at': '2026-12-07T08:00:00Z'})

    def test_a_clean_stop_or_a_boot_that_only_the_check_saw_records_no_cut(self):
        for extra, source in (({'stop': True}, 'boot'), ({}, 'check')):
            with self.subTest(source=source, stop=bool(extra)):
                (self.m.ROOT / 'boxa-dom0.jsonl').unlink(missing_ok=True)
                self.booted(B, '2026-12-07T08:00:00Z') if source == 'boot' else self.m.observe(
                    {'boxa-dom0': {'boot_id': B, 'booted_at': 1000}})
                if extra:
                    with (self.m.ROOT / 'boxa-dom0.jsonl').open('a') as history:
                        history.write(json.dumps({'event': 'stop', 'boot_id': B, 'at': '2026-12-07T09:00:00Z'}) + '\n')
                self.m.start()
                self.assertNotIn('unclean-stop', [e['event'] for e in self.lines()])

    def test_ntpd_runs_the_helper_and_other_arguments_are_refused(self):
        policy = yaml.safe_load((ROOT / 'ansible/inventory-policy/group_vars/dom0.yml').read_text())
        options = policy['dom0_ntpd_opts'].split()
        self.assertEqual(options[options.index('-S') + 1], '/usr/local/sbin/klokast-boot-history')
        for argv in (['alive'], ['periodic', 'x'], []):
            with self.subTest(argv=argv), self.assertRaisesRegex(RuntimeError, 'ntpd event'): self.m.main(argv)

    def test_the_installation_saves_the_service_and_provisioning_has_it(self):
        tasks = yaml.safe_load((ROLE / 'tasks/main.yml').read_text())
        includes = next(t for t in tasks if 'loop' in t)['loop']
        alive = next(t['ansible.builtin.file'] for t in tasks if t.get('ansible.builtin.file', {}).get('owner') == 'ntp')
        self.assertEqual((alive['path'], alive['mode']), ('{{ dom0_data_mount_path }}/klokast-boot-history/alive', '0755'))
        self.assertEqual(includes, ['usr/local/sbin/klokast-boot-history', 'etc/init.d/klokast-boot-history'])
        self.assertIn('dom0-boot-history', (ROOT / 'ansible/playbooks/23-dom0-xen-host.yml').read_text())


class Controller(unittest.TestCase):
    def test_a_machine_states_only_its_own_boot(self):
        good = 'hostname boxa-router\nboot %s\nclock 2000\nuptime 500\n' % A
        with patch.object(boot_history.machine_status, 'run_probe', return_value=good):
            self.assertEqual(boot_history.current('boxa-router'), {'boot_id': A, 'booted_at': 1500})
            with self.assertRaisesRegex(RuntimeError, 'reports the hostname'): boot_history.current('boxa-vpn-egress')
        for bad in (good + 'extra 1\n', good.replace('500', '\x1b[31m'), good.replace('clock 2000\n', ''), good + good):
            with self.subTest(bad=bad), patch.object(boot_history.machine_status, 'run_probe', return_value=bad), \
                    self.assertRaisesRegex(RuntimeError, 'boot status'):
                boot_history.current('boxa-router')

    def check(self, boots, errors=None, code=0, controllers=('boxa',)):
        calls = []
        def run(argv, **kwargs):
            calls.append(argv); return type('R', (), {'returncode': code, 'stdout': '', 'stderr': ''})()
        declared = {'boxa-dom0': 'running', 'boxa-router': 'running', 'boxb-dom0': 'running', 'boxb-router': 'running'}
        # With one controller, boxa-ops owns boxa and boxb, which has no controller.
        view = authority_fixture.view('boxa', authority_fixture.instance(controllers))
        with patch.object(boot_history.subprocess, 'run', run), \
                patch.object(boot_history.platform_source, 'snapshot', return_value=view), \
                patch.object(boot_history.machine_status, 'machines', return_value=declared), \
                patch.object(boot_history, 'observe', return_value=(boots, errors or {})) as observe:
            value = boot_history.check()
        self.observed = observe.call_args.args[0]
        return value, calls

    def test_the_check_writes_each_boot_to_its_own_dom0(self):
        boot = {'boot_id': A, 'booted_at': 1}
        value, calls = self.check({n: boot for n in ('boxa-dom0', 'boxa-router', 'boxb-dom0', 'boxb-router')})
        self.assertEqual(value, {'state': 'complete', 'observed': 4})
        variables = json.loads(calls[0][-1])['boot_observations']
        self.assertEqual({host: sorted(v) for host, v in variables.items()},
                         {'boxa-dom0': ['boxa-dom0', 'boxa-router'], 'boxb-dom0': ['boxb-dom0', 'boxb-router']})

    def test_an_unreachable_dom0_does_not_stop_the_other_box(self):
        boot = {'boot_id': A, 'booted_at': 1}
        value, calls = self.check({n: boot for n in ('boxa-router', 'boxb-dom0')}, {'boxa-dom0': 'no answer'})
        self.assertEqual(value['state'], 'incomplete')
        self.assertEqual(calls[0][calls[0].index('--limit') + 1], 'boxb-dom0')
        value, _ = self.check({'boxb-dom0': boot}, code=2)
        self.assertEqual(value['state'], 'failed')

    def test_each_controller_observes_only_the_boxes_that_it_owns(self):
        boot = {'boot_id': A, 'booted_at': 1}
        value, calls = self.check({n: boot for n in ('boxa-dom0', 'boxa-router')}, controllers=('boxa', 'boxb'))
        self.assertEqual(sorted(self.observed), ['boxa-dom0', 'boxa-router'])
        self.assertEqual(calls[0][calls[0].index('--limit') + 1], 'boxa-dom0')
        with patch.object(boot_history, 'check', return_value={'state': 'complete'}) as check:
            self.assertEqual(boot_history.nightly(), {'state': 'complete'})
        check.assert_called_once_with()

    def test_the_reader_refuses_unsafe_values(self):
        line = 'boxa-dom0 ' + json.dumps({'event': 'boot', 'boot_id': A, 'at': '2026-01-01T00:00:00Z', 'source': 'boot', 'kernel': '6.18'})
        self.assertEqual(len(boot_history.history([line, line])['boxa-dom0']), 1)
        cut = 'boxa-dom0 ' + json.dumps({'event': 'unclean-stop', 'boot_id': A, 'at': '2026-01-01T05:00:00Z'})
        self.assertEqual(boot_history.history([line, cut])['boxa-dom0'][0]['last_alive'], 1767243600)
        with self.assertRaisesRegex(RuntimeError, 'invalid boot history'): boot_history.history([line, cut.replace('05:00', 'xx:00')])
        for old, new in (('6.18', '\\u001b[0m'), (A, 'x'), ('"boot",', '"other",'), ('"event": "boot"', '"event": "x"'), ('2026', '20x6')):
            with self.subTest(new=new), self.assertRaisesRegex(RuntimeError, 'invalid boot history'):
                boot_history.history([line.replace(old, new)])


class Describe(unittest.TestCase):
    def ends(self, target, boots, live=None, updates=()):
        return [row['end'] for row in boot_history.describe(target, boots, live, updates)]

    def test_only_a_recorded_dom0_boot_proves_a_stop_without_record(self):
        live = {'boot_id': C, 'booted_at': 300}
        boots = [dict(boot_id=A, at=100, source='boot', stopped_at=190), dict(boot_id=B, at=200, source='boot')]
        self.assertEqual(self.ends('boxa-dom0', boots, live), ['clean', 'no stop record', 'running'])
        # The check saw this boot, so the service was possibly not installed.
        self.assertEqual(self.ends('boxa-dom0', [boots[0], dict(boots[1], source='check')], live), ['clean', 'unknown', 'running'])
        # A VM never proves it.
        self.assertEqual(self.ends('boxa-router', [dict(boots[1], source='check')], live), ['unknown', 'running'])
        # Without a later boot the machine can still run.
        self.assertEqual(self.ends('boxa-dom0', boots), ['clean', 'unknown'])

    def test_a_current_boot_that_the_check_did_not_see_is_shown(self):
        rows = boot_history.describe('boxa-router', [], {'boot_id': C, 'booted_at': 300}, [])
        self.assertEqual([(r['source'], r['end']) for r in rows], [('live', 'running')])

    def test_an_update_explains_only_the_boot_that_the_check_saw_after_it(self):
        update = {'operation': 'd' * 24, 'at': 500, 'seeded': False}
        def operation(boot, update=update): return boot_history.describe('boxa-router', [boot], None, [update])[0].get('operation')
        boot = dict(boot_id=A, at=300, source='check', seen=900)
        self.assertEqual(operation(boot), 'd' * 24)
        # The check saw this boot before the update, so the update started another boot.
        self.assertIsNone(operation(dict(boot, seen=400)))
        self.assertIsNone(operation(boot, dict(update, seeded=True)))
        self.assertIsNone(operation(boot, dict(update, at=200)))
        self.assertIsNone(operation(dict(boot, seen=9000), dict(update, at=8000)))


class Show(unittest.TestCase):
    def test_selected_machines_come_from_the_declaration(self):
        declared = {'boxa-dom0': 'running', 'boxa-router': 'running', 'boxb-dom0': 'running'}
        with patch.object(boot_history.platform_source, 'snapshot', return_value={'instance': {}}), \
                patch.object(boot_history.machine_status, 'machines', return_value=declared), \
                patch.object(boot_history.machine_status, 'run_probe', side_effect=RuntimeError('no answer')):
            with self.assertRaisesRegex(RuntimeError, 'boxc-router: not a declared machine'): boot_history.show(['boxc-router'])
            value = boot_history.show(['boxa-router'])['machines']
        self.assertEqual([(m['target'], m['history_error'], m['error']) for m in value],
                         [('boxa-router', 'boxa-dom0: no answer', 'no answer')])


class KkPowerCuts(unittest.TestCase):
    # Paris in winter; the runner has no tz database.
    ZONE = datetime.timezone(datetime.timedelta(hours=1))

    def run_kk(self, machines, *argv, history_error=None):
        calls, out = [], io.StringIO()
        instance = {'boxes': {'boxa': {'country': 'FR'}, 'boxb': {'country': 'CN'}}}
        def remote(user, host, command, **kwargs):
            calls.append((host, command))
            return {'observed_at': 1, 'machines': [dict(target=t, boots=b, **({'history_error': history_error} if history_error else {}))
                                                   for t, b in machines.items()]}
        with patch.object(client, 'authority', return_value={'platform_owner': 'boxa'}), \
                patch.object(client, 'declared_boxes', return_value=['boxa', 'boxb']), \
                patch.object(client.air, 'read_json', return_value=instance), \
                patch.object(client, 'box_zone', side_effect=lambda c: {'FR': 'Europe/Paris', 'CN': 'Asia/Shanghai'}[c]), \
                patch.object(client.zoneinfo, 'ZoneInfo', return_value=self.ZONE), \
                patch.object(client, 'remote', side_effect=remote), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = client.main(['--instance', 'instance', 'powercuts', *argv])
        return code, out.getvalue(), calls

    def seconds(self, text): return int(datetime.datetime.fromisoformat(text).timestamp())

    def test_each_cut_shows_its_local_start_end_and_longest_duration(self):
        s = self.seconds
        boots = [dict(at=s('2026-11-28T05:36:02+00:00'), end='no stop record', source='boot'),
                 dict(at=s('2026-11-28T19:52:51+00:00'), end='clean', source='boot'),
                 dict(at=s('2026-12-02T05:23:26+00:00'), end='no stop record', source='boot', last_alive=s('2026-12-07T22:58:00+00:00')),
                 dict(at=s('2026-12-07T23:25:37+00:00'), end='running', source='live')]
        # The watchdog return of an update candidate: the next boot records the same operation.
        boots[2:2] = [dict(at=s('2026-12-01T10:46:21+00:00'), end='no stop record', source='boot', operation='a' * 24, work='update'),
                      dict(at=s('2026-12-01T11:46:44+00:00'), end='clean', source='boot', operation='a' * 24, work='update')]
        code, out, calls = self.run_kk({'boxa-dom0': boots}, 'boxa')
        self.assertEqual((code, calls), (0, [('boxa-ops', [client.REMOTE_REPO + '/ansible/bin/boot-history', 'show', 'boxa-dom0'])]))
        self.assertIn('# boxa (Europe/Paris)', out)
        rows = [line.split('  ') for line in out.splitlines() if line[:1].isdigit() or line.startswith('#  ')]
        self.assertEqual([[v.strip() for v in row if v.strip()] for row in rows],
                         [list(client.POWER_CUT_HEADER),
                          ['1', '2026-11-28', '-', '20:52', '-'],
                          ['2', '2026-12-07', '23:58', '2026-12-08 00:25', '27min']])
        self.assertNotRegex(out.lower(), 'evidence|status')

    def test_all_boxes_without_a_name_and_an_unread_history_needs_attention(self):
        code, out, calls = self.run_kk({'boxa-dom0': [], 'boxb-dom0': []}, history_error='boxb-dom0: no answer')
        self.assertEqual((code, calls[0][1][2:]), (1, ['boxa-dom0', 'boxb-dom0']))
        self.assertIn('# boxb (Asia/Shanghai)', out)
        self.assertEqual(out.count('No power cut is recorded.'), 2)
        self.assertIn('The boot history was not read from boxb-dom0: no answer', out)

    def test_an_undeclared_box_does_not_connect(self):
        code, out, calls = self.run_kk({}, 'boxc')
        self.assertEqual((code, calls), (2, []))
        self.assertIn('boxc is not a declared box', out)

    def test_the_zone_of_a_box_is_the_first_zone_of_its_country(self):
        with tempfile.TemporaryDirectory() as directory:
            table = Path(directory) / 'zone.tab'
            table.write_text('# comment\nCN\t+3114+12128\tAsia/Shanghai\tBeijing\nCN\t+4348+08735\tAsia/Urumqi\nFR\t+4852+00220\tEurope/Paris\n')
            with patch.object(client, 'ZONE_TAB', table):
                self.assertEqual([client.box_zone('CN'), client.box_zone('FR')], ['Asia/Shanghai', 'Europe/Paris'])
                with self.assertRaisesRegex(ValueError, 'XX has no time zone'): client.box_zone('XX')


class KkBoots(unittest.TestCase):
    def run_kk(self, machines, *argv):
        calls, out = [], io.StringIO()
        def remote(user, host, command, **kwargs):
            calls.append(command); return {'observed_at': 1, 'machines': machines}
        with patch.object(client, 'authority', return_value={'platform_owner': 'boxa'}), \
                patch.object(client, 'remote', side_effect=remote), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = client.main(['--instance', 'instance', 'boots', *argv])
        return code, out.getvalue(), calls

    BOOTS = [dict(at=1000 + i, end='no stop record', source='boot', corrected=False) for i in range(5)]

    def test_selected_machines_show_all_boots_newest_first(self):
        machine = dict(target='boxa-dom0', boots=[*self.BOOTS,
            dict(at=9000, end='clean', stopped_at=9600, source='boot', operation='c' * 24, work='reboot', kernel='6.18', corrected=True),
            dict(at=12000, end='running', source='live')])
        code, out, calls = self.run_kk([machine], 'boxa-dom0', 'boxa-router')
        self.assertEqual((code, calls[0][1:]), (0, ['show', 'boxa-dom0', 'boxa-router']))
        rows = [line.split(None, 1)[1] for line in out.splitlines() if line.startswith('boxa-dom0')]
        self.assertEqual(len(rows), 7)
        self.assertRegex(rows[0], '^1970-01-01 03:20  running .*not recorded yet')
        self.assertRegex(rows[1], '^1970-01-01 02:30  clean stop 1970-01-01 02:40  reboot c{24}; clock corrected; kernel 6.18$')
        self.assertIn('NO STOP RECORD', rows[2])

    def test_without_a_machine_the_list_is_short(self):
        code, out, _ = self.run_kk([dict(target=t, boots=self.BOOTS) for t in ('boxa-dom0', 'boxb-dom0')])
        self.assertEqual((code, sum(line.startswith('box') for line in out.splitlines())), (0, 6))

    def test_an_unread_source_needs_attention_and_hides_nothing_else(self):
        code, out, _ = self.run_kk([
            dict(target='boxa-router', boots=[], error='no answer', history_error='boxa-dom0: no answer'),
            dict(target='boxb-vpn-egress', boots=[])])
        self.assertEqual(code, 1)
        self.assertIn('boxa-router did not report its current boot: no answer', out)
        self.assertIn('The boot history was not read from boxa-dom0: no answer', out)
        self.assertRegex(out, r'boxb-vpn-egress +- +- +no recorded boot\n')

    def test_an_invalid_name_does_not_connect(self):
        code, out, calls = self.run_kk([], '--', '-x;y')
        self.assertEqual((code, calls), (2, []))


if __name__ == '__main__':
    unittest.main()
