"""Fixed Platform VM image and storage policy, shared by lifecycle executors."""
import re

PROFILES = {
    'vpn-egress': 'vpn-egress-alpine-v1',
    'router': 'router-alpine-v3',
    'ops': 'ops-alpine-v1',
    'air': 'air-alpine-v1',
}
INFRASTRUCTURE = ('ops', 'air')
RETAINED = ('router', *INFRASTRUCTURE)
ROOT_GIB = {'router': 4, 'vpn-egress': 8, 'ops': 100, 'air': 50}
DATA_GIB = 50
# A runner is BOX-air. Each additional runner of the box is BOX-air-SLUG, with the
# role air-SLUG (doc/airunner.md#runner-names).
RUNNER = re.compile(r'([a-z0-9][a-z0-9-]*)-(air(?:-[a-z0-9]{1,12})?)')
RUNNER_NUMBERS = range(2, 10)
KERNEL_ARGUMENTS = 'console=hvc0 panic=1 root=/dev/xvda rootfstype=ext4 modules=ext4 rw'
# OPS-1: the controller root is read-only under a tmpfs overlay, so each boot
# starts from the accepted root; state is on the retained binds
# (doc/platform-updates.md#retained-controller-and-runner-state).
DISPOSABLE_ROOT = 'console=hvc0 panic=1 root=/dev/xvda rootfstype=ext4 modules=ext4,overlay overlaytmpfs=yes rw'


def runner(name):
    """The box and the role of a runner name, or None."""
    match = RUNNER.fullmatch(name)
    return (match[1], match[2]) if match else None


def is_runner(role):
    return isinstance(role, str) and runner('box-' + role) == ('box', role)


def kind(role):
    """The common role of a VM role: air for each runner."""
    return 'air' if is_runner(role) else role


def runner_roles(names, box):
    """The runner roles that NAMES declares on BOX, the runner without a slug first."""
    return sorted(value[1] for value in map(runner, names) if value and value[0] == box)


def kernel_arguments(role):
    """The domain kernel arguments of a new root. They are part of its configuration identity."""
    profile(role)
    return DISPOSABLE_ROOT if role == 'ops' else KERNEL_ARGUMENTS


def profile(role):
    try:
        return PROFILES[kind(role)]
    except KeyError:
        raise RuntimeError('unsupported Platform VM role: ' + str(role)) from None
