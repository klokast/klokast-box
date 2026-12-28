"""Name the configuration that a replacement root receives.

The image identity names the qualified image. This identity names the public
recipe and the declared inputs that the configuration applies to the same root:
before boot through the finalizer (the runner) or after boot. An update replaces the root when either identity differs from the
installed root. Mechanisms that change state in place own their inputs, so
those inputs are not part of this identity: the controller checkout
(controller-checkout-update) and the Platform resource rules on routers and
controllers (platform-resources).
"""
import hashlib
import json
from pathlib import Path
import subprocess

import platform_resource_model as model
import platform_source
import vm_lifecycle_roles as roles
from platform_updates import digest

REPO = Path(__file__).resolve().parents[2]
ROLE_DIRECTORY = 'ansible/roles/'
GROUP_VARS = 'ansible/inventory-policy/group_vars/'

# Each recipe lists the configuration playbooks (the runner render before boot and
# the post-boot playbooks), the complete roles they import, and the
# files that those roles copy from outside their own directory. A repository test
# parses the playbooks and fails when a reference is missing here.
RECIPES = {
    'air': {
        # The controller renders the runner files before boot; checks run after boot.
        'playbooks': {'74-air-candidate-render.yml': None, '74-vm-infrastructure-configure.yml': 'air'},
        'roles': ('air-candidate', 'air-verification'),
        # The image recipe owns the static runner root files (vm_template_inputs.AIR_BASE_FILES and the pinned runner commit)
        # and the runner firewall. air-candidate renders these templates of other roles.
        'files': ('ansible/roles/vm-dns/templates/dns-filter.nft.j2',
                  'ansible/roles/vm-dns/templates/dns-hook.sh.j2',
                  'ansible/lib/ssh-crypto-policy.conf'),
    },
    'ops': {
        # The guardian renders the controller files before boot; the finalizer writes
        # them and installs the tree. No play changes the root after boot.
        'playbooks': {'74-ops-candidate-render.yml': None},
        'roles': ('ops-candidate',),
        'files': ('ansible/roles/ops-controller/tasks/rendered-files.yml',
                  'ansible/roles/ops-controller/tasks/nightly-schedule.yml',
                  'ansible/roles/ops-controller/files/tree-files.json'),
        # Each source of this list; the finalizer of a new root installs them.
        'tree': 'ansible/roles/ops-controller/files/tree-files.json',
    },
    'vpn-egress': {
        'playbooks': {'69-vpn-egress-runtime.yml': None},
        'roles': ('vm-dns', 'vpn-egress-runtime'),
        'files': (),
    },
    'router': {
        'playbooks': {'74-router-candidate-render.yml': None},
        'roles': ('router', 'router-boot-assignment', 'router-verification'),
        'files': (),
    },
}
RECIPE_OF = {'air': 'air', 'ops': 'ops', 'vpn-egress': 'vpn-egress', 'router': 'router'}


def file_digest(path):
    return hashlib.sha512(path.read_bytes()).hexdigest()


def tree_sources(name, *, repo=REPO):
    """The public sources that a tree file list installs: its files, and each Python module of its module directories."""
    value = json.loads((repo / name).read_text())
    return ([entry['source'] for entry in value['files']] +
            [str(path.relative_to(repo)) for entry in value['modules'] for path in sorted((repo / entry['source']).glob('*.py'))])

FORMER_KERNEL_ARGUMENTS = 'console=hvc0 panic=1 root=/dev/xvda rootfstype=ext4 modules=ext4 rw'

def recipe(role, *, repo=REPO):
    """Hash the public files that configure a root of this role after boot."""
    if roles.kind(role) not in RECIPE_OF:
        raise RuntimeError('no configuration recipe is declared for role ' + role)
    spec = RECIPES[RECIPE_OF[roles.kind(role)]]
    names = ['ansible/playbooks/' + name for name in spec['playbooks']] + list(spec['files'])
    if 'tree' in spec:
        names += tree_sources(spec['tree'], repo=repo)
    for name in spec['roles']:
        directory = repo / (ROLE_DIRECTORY + name)
        if not directory.is_dir():
            raise RuntimeError('configuration recipe names a missing role: ' + name)
        names += [str(path.relative_to(repo)) for path in directory.rglob('*')
                  if path.is_file() and '__pycache__' not in path.parts]
    files = {}
    for name in sorted(set(names)):
        path = repo / name
        if not path.is_file():
            raise RuntimeError('configuration recipe names a missing file: ' + name)
        files[name] = file_digest(path)
    return files


def host_inventory(host, graph, *, repo=REPO):
    """Select the Instance values and group policy that Ansible gives this host."""
    hostvars = graph.get('_meta', {}).get('hostvars', {})
    if host not in hostvars:
        raise RuntimeError('Instance inventory does not declare host ' + host)
    groups = {name for name, row in graph.items() if name != '_meta' and host in row.get('hosts', [])}
    while True:
        parents = {name for name, row in graph.items()
                   if name != '_meta' and name not in groups and groups & set(row.get('children', []))}
        if not parents:
            break
        groups |= parents
    groups.add('all')
    policy = {name: file_digest(repo / (GROUP_VARS + name + '.yml'))
              for name in sorted(groups) if (repo / (GROUP_VARS + name + '.yml')).is_file()}
    return {'hostvars': hostvars[host], 'groups': {name: graph.get(name, {}).get('vars', {}) for name in sorted(groups)},
            'group_vars': policy}


def instance_inventory():
    value = json.loads(platform_source.as_controller(
        [str(platform_source.BINARY), 'inventory', '--instance', str(platform_source.INSTANCE), '--json']))
    if value.get('valid') is not True:
        raise RuntimeError('Instance inventory is invalid; the configuration identity is unknown')
    return value['projection']['inventory']


def declared(box, role, *, repo=REPO):
    """Return the declared values that the post-boot configuration of this root applies."""
    if roles.kind(role) in roles.INFRASTRUCTURE:
        from vm_control_configuration import declared_runner, guest_config
        view = platform_source.snapshot()['rendered']['projection']
        value = {'creation': guest_config(box, role, view=view)}
        if roles.is_runner(role):
            # The runner permissions name each declared controller (air-candidate role).
            instance = platform_source.snapshot()['instance']
            value['controllers'] = sorted(instance.get('controllers', []))
            value['runner'] = declared_runner(box + '-' + role, instance)
        if role == 'ops':
            import ops_replacement_inputs as inputs
            value['instance_repository'] = inputs.run(['git', '-C', inputs.INSTANCE, 'remote', 'get-url', 'origin'])
            # The nightly jobs of the controller follow the owners, the guardians and their windows
            # (doc/platform-deploy.md#nightly-schedule): a change replaces the controller.
            authority = platform_source.snapshot()['controllers']
            value['schedule'] = {key: authority[key] for key in ('owners', 'guardians', 'maintenance_hours')}
        return value
    if role == 'vpn-egress':
        import vpn_egress_provisioning
        snapshot = platform_source.snapshot()
        topology = model.load_topology(repo_root=repo)
        config = model.registry_box_configs(snapshot['rendered']['projection']['registry'], topology)[box]
        return {'vpn': vpn_egress_provisioning.configuration_signature(box, config, topology, repo=repo)}
    if role == 'router':
        import platform_resource_compiler as compiler
        import command_failure
        result = subprocess.run([str(repo / 'ansible/bin/platform-resources'), 'show'],
                                capture_output=True, text=True, timeout=180)
        if result.returncode:
            raise RuntimeError('platform-resources show failed (' + command_failure.detail(result) + ')')
        compiled = json.loads(result.stdout)
        # App include files are excluded: platform-apply changes them in place.
        return {'router': compiler.box_access_router_vars(compiled, box)}
    raise RuntimeError('no declared configuration is defined for role ' + role)


def describe(box, role, *, repo=REPO):
    """Return the SHA-512 that names the configuration of a new root for box-role, and the hash of each component.

    The component names go to the update history, so a name never holds an Instance value.
    """
    value = {'kind': 'klokast.vm-configuration-identity.v1', 'box': box, 'role': role,
             'recipe': recipe(role, repo=repo),
             'inventory': host_inventory(box + '-' + role, instance_inventory(), repo=repo),
             'declared': declared(box, role, repo=repo)}
    # The dom0 engine boots the new root with these arguments; they are in neither the image nor
    # the recipe. Each root of before this field was booted with FORMER_KERNEL_ARGUMENTS, so
    # only other arguments enter the identity: equal arguments keep the identity of that root.
    if roles.kernel_arguments(role) != FORMER_KERNEL_ARGUMENTS:
        value['kernel_arguments'] = roles.kernel_arguments(role)
    groups = {}
    for name, checksum in value['recipe'].items():
        inside = name.startswith(ROLE_DIRECTORY)
        # One component for each module directory keeps the update history short.
        component = ('role ' + name[len(ROLE_DIRECTORY):].split('/')[0] if inside else
                     'Python modules of ' + name.rsplit('/', 1)[0] if name.endswith('.py') else name)
        groups.setdefault(component, {})[name] = checksum
    components = {name: digest(files) for name, files in groups.items()}
    components.update({'group policy ' + name: checksum for name, checksum in value['inventory']['group_vars'].items()})
    components['Instance values'] = digest({key: value['inventory'][key] for key in ('hostvars', 'groups')})
    components['declared role values'] = digest(value['declared'])
    components['domain kernel arguments'] = digest(value.get('kernel_arguments', FORMER_KERNEL_ARGUMENTS))
    return digest(value), components


def compute(box, role, *, repo=REPO):
    """Return the SHA-512 that names the configuration of a new root for box-role."""
    return describe(box, role, repo=repo)[0]
