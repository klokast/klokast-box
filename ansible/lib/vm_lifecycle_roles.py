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


def profile(role):
    try:
        return PROFILES[role]
    except KeyError:
        raise RuntimeError('unsupported Platform VM role: ' + str(role)) from None
