"""Fixed Platform VM image and storage policy, shared by lifecycle executors."""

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
KERNEL_ARGUMENTS = 'console=hvc0 panic=1 root=/dev/xvda rootfstype=ext4 modules=ext4 rw'
# OPS-1: the controller root is read-only under a tmpfs overlay, so each boot
# starts from the accepted root; state is on the retained binds
# (doc/platform-updates.md#retained-controller-and-runner-state).
DISPOSABLE_ROOT = 'console=hvc0 panic=1 root=/dev/xvda rootfstype=ext4 modules=ext4,overlay overlaytmpfs=yes rw'


def kernel_arguments(role):
    """The domain kernel arguments of a new root. They are part of its configuration identity."""
    profile(role)
    return DISPOSABLE_ROOT if role == 'ops' else KERNEL_ARGUMENTS


def profile(role):
    try:
        return PROFILES[role]
    except KeyError:
        raise RuntimeError('unsupported Platform VM role: ' + str(role)) from None
