"""Controller authority for tests, calculated with the code of the installed guard.

The tests use these views instead of hand-written owners and guardians, so a
fixture cannot drift from doc/architecture.md#authority.
"""
from importlib.machinery import SourceFileLoader
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GUARD = ROOT / 'ansible/roles/ops-controller/files/klokast-controller-guard'


def guard_module(name='authority_fixture_guard'):
    loader = SourceFileLoader(name, str(GUARD))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


GUARD_MODULE = guard_module()


def instance(controllers=('boxa', 'boxb'), boxes=None, platform_owner=None, **fields):
    """Return the authority fields of an Instance: boxes, controllers and platform-owner."""
    names = sorted(boxes if boxes is not None else set(controllers) | {'boxa', 'boxb'})
    value = {'boxes': {box: {} for box in names}, 'controllers': list(controllers),
             'platform-owner': platform_owner or sorted(controllers)[0]}
    value.update(fields)
    return value


def controllers(local, value=None):
    """Return the `controllers` part of a platform_source snapshot, for the controller of box LOCAL."""
    calculated = GUARD_MODULE.authority(value or instance())
    return {'local': local, 'platform_owner': calculated['platform_owner'], 'owners': calculated['owners'],
            'guardians': calculated['guardians'], 'maintenance_window_hours': calculated['maintenance_window_hours'],
            'maintenance_hours': calculated['maintenance_hours']}


def view(local='boxa', value=None, **extra):
    """Return a platform_source snapshot with the Instance VALUE, for the controller of box LOCAL."""
    value = value or instance()
    result = {'instance': value, 'controllers': controllers(local, value)}
    result.update(extra)
    return result


def status(local, value=None):
    """Return the `klokast-controller-guard --status --json` value of LOCAL-ops."""
    value = value or instance()
    calculated = GUARD_MODULE.authority(value)
    base = {'schema_version': GUARD_MODULE.SCHEMA_VERSION, 'configured': False, 'hostname': local + '-ops',
            'box': local}
    if local not in calculated['controllers']:
        return dict(base, **calculated, error=local + ' is not in Instance controllers')
    return dict(base, **calculated, configured=True, platform=calculated['platform_owner'] == local,
                owned_boxes=sorted(b for b, o in calculated['owners'].items() if o == local),
                guarded_boxes=sorted(b for b, g in calculated['guardians'].items() if g == local),
                checked_at='2026-11-29T00:00:00Z')
