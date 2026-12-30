"""Shared controller and runner guest configuration for creation and replacement."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import log_retention
import platform_resource_compiler as compiler
import platform_resource_model as model
import vm_lifecycle_roles as vm_roles

REPO = Path(__file__).resolve().parents[2]

def guest_config(box, role, uid=1004, gid=1004, *, view=None):
    topology = model.load_topology(repo_root=REPO)
    runner = vm_roles.is_runner(role)
    zone = topology['zones']['usr'] if runner else topology['control_zones']['ops']
    if view is None:
        import platform_source
        view = platform_source.snapshot()["rendered"]["projection"]
    box_config = view['registry']['boxes'][box]
    if 'bootstrap_dns' not in box_config:
        raise RuntimeError('Instance projection lacks country DNS policy; update the controller CLI first')
    name = box + '-' + role
    network = model.runner_network(topology, compiler.runner_number(view['registry'], name)) if runner else None
    address = network['ipv4'] if runner else zone['vm_ipv4_address']
    return {'kind': 'klokast.infrastructure-config.v1', 'box': box, 'role': vm_roles.kind(role),
            # The guest of an additional runner has the role air; only its hostname has the slug (doc/airunner.md#runner-names).
            **({'slug': role.removeprefix('air-')} if role != vm_roles.kind(role) else {}),
            'bridge': zone['bridge'], 'bootstrap_dns': model.bootstrap_dns(box_config),
            'address': address + '/' + str(zone['router_ipv4_prefix']), 'gateway': zone['router_ipv4_address'],
            # The dom0 address of the controller link; no first-contact key exists.
            **({'bootstrap_source': zone['dom0_ipv4_address']} if role == 'ops' else {}),
            # The runner has a private IPv6 for Tailscale UDP only; see doc/architecture.md#runner-ipv6.
            **({'address6': network['ipv6'] + '/' + str(zone['ipv6_prefix_length']),
                'gateway6': zone['router_ipv6_address']} if runner else {}),
            'agent_uid': uid, 'agent_gid': gid}



def ops_files(box, *, repo=REPO, inventory=None):
    """Render the controller files that depend on inventory values.

    The finalizer writes them before the first boot; see
    doc/controller.md#controller-source. The render runs on the guardian and
    does not connect to a controller.
    """
    with tempfile.TemporaryDirectory(prefix='ops-candidate-') as directory:
        work = Path(directory)
        arguments, result = work / 'arguments.json', work / 'ops-files.json'
        arguments.write_text(json.dumps({'ops_candidate_result': str(result)}))
        # The playbook output goes to the operation log, not to the JSON result.
        completed = subprocess.run(
            ['ansible-playbook', '-i', str(inventory or repo / 'ansible/execution-inventory/hosts'),
             str(repo / 'ansible/playbooks/74-ops-candidate-render.yml'), '--limit', box + '-ops',
             '-e', '@' + str(arguments)],
            cwd=repo, env=dict(os.environ, ANSIBLE_CONFIG=str(repo / 'ansible/ansible.cfg')),
            stdout=sys.stderr, stderr=sys.stderr, timeout=300)
        if completed.returncode or not result.is_file():
            raise RuntimeError('rendering the controller files of ' + box + '-ops failed; '
                               'read the 74-ops-candidate-render.yml output above')
        return json.loads(result.read_text())


def declared_runner(name, instance=None):
    """Return the declared values in the files of the runner NAME, from the verified Instance."""
    if instance is None:
        import platform_source
        instance = platform_source.snapshot()['instance']
    declaration = instance['airunners'].get(name)
    if declaration is None:
        raise RuntimeError('the Instance does not declare the runner ' + name)
    harness = declaration['harness']
    return {'harness': harness, 'git_user': instance['airunner-git-users'][harness],
            'retention_days': log_retention.runner_days(instance)}


def runner_files(name, public, *, repo=REPO, inventory=None):
    """Render the files of the runner NAME that depend on Instance values.

    The image finalizer writes them before the first boot, so no step after boot
    changes the runner root. The render runs on the controller and does not
    connect to a runner.
    """
    runner = declared_runner(name)
    with tempfile.TemporaryDirectory(prefix='air-candidate-') as directory:
        work = Path(directory)
        arguments, result = work / 'arguments.json', work / 'runner-files.json'
        arguments.write_text(json.dumps({'air_candidate_result': str(result),
                                         'air_candidate_bootstrap_dns': public['bootstrap_dns'],
                                         'air_candidate_git_user': runner['git_user'],
                                         'air_candidate_retention_days': runner['retention_days'],
                                         'air_candidate_harness': runner['harness']}))
        # The playbook output goes to the operation log, not to the JSON result.
        completed = subprocess.run(
            ['ansible-playbook', '-i', str(inventory or repo / 'ansible/execution-inventory/hosts'),
             str(repo / 'ansible/playbooks/74-air-candidate-render.yml'), '--limit', name,
             '-e', '@' + str(arguments)],
            cwd=repo, env=dict(os.environ, ANSIBLE_CONFIG=str(repo / 'ansible/ansible.cfg')),
            stdout=sys.stderr, stderr=sys.stderr, timeout=300)
        if completed.returncode or not result.is_file():
            raise RuntimeError('rendering the runner files of ' + name + ' failed; '
                               'read the 74-air-candidate-render.yml output above')
        return json.loads(result.read_text())
