"""Explicit non-live leaf responses for consumer_absence_commands only."""

import hashlib
import json
import os
from contextlib import contextmanager, ExitStack, nullcontext
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).parent))
from consumer_absence_commands import stable


def source_event(operation):
    trace = os.environ.get('KLOKAST_ABSENCE_TRACE')
    if trace:
        with Path(trace).open('a') as stream:
            stream.write(json.dumps({'boundary': 'source-reader', 'program': 'klokast',
                                     'operation': operation}, sort_keys=True) + '\n')


def simulated_host(view):
    """Return the hostname of the simulated controller.

    Each matrix command runs on the owner of its box, so the matrix names that
    owner. Without a name, the simulated controller is the platform owner.
    Only the fixture programs of the disposable view read this name.
    """
    return os.environ.get('KLOKAST_ABSENCE_HOST') or json.loads((view / 'controller.json').read_text())['platform_owner'] + '-ops'


def guard(view):
    """Load the checked-in controller guard of the view with a fixed clock and the simulated host."""
    import importlib.util
    from datetime import datetime, timezone
    from importlib.machinery import SourceFileLoader
    loader = SourceFileLoader('absence_guard', str(view / 'ansible/roles/ops-controller/files/klokast-controller-guard'))
    spec = importlib.util.spec_from_loader('absence_guard', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 1, 1, tzinfo=tz or timezone.utc)

    module.datetime = Fixed
    module.INSTANCE = view / 'private/instance/klokast-instance.json'
    module.socket = type('Host', (), {'gethostname': staticmethod(lambda: simulated_host(view))})
    return module


@contextmanager
def replaced(target, name, value):
    # unittest.mock imports asyncio, which each of the many fixture processes would pay for.
    original = getattr(target, name)
    setattr(target, name, value)
    try:
        yield
    finally:
        setattr(target, name, original)


@contextmanager
def source_fixture(view):
    """Supply controller and `klokast` projection replies only in a test process.

    The real snapshot and reader validation still run. No production reader
    accepts a fixture flag or environment switch.
    """
    import platform_source as source
    import platform_resource_runtime as runtime
    registry = json.loads((view / 'registry.json').read_text())
    inventory = json.loads((view / 'inventory.json').read_text())
    instance = view / 'private/instance'

    def projection(argv):
        args = [str(value) for value in argv]
        for operation in ('registry', 'inventory'):
            if args == [str(source.BINARY), operation, '--instance', str(instance), '--json']:
                source_event(operation)
                value = dict(registry) if operation == 'registry' else {'projection': inventory}
                value.update(valid=True, kind='klokast.' + operation + '.v1')
                value['inputs'] = [{'path': 'klokast-instance.json',
                    'sha512': hashlib.sha512((instance / 'klokast-instance.json').read_bytes()).hexdigest()}]
                return json.dumps(value)
        raise AssertionError('source fixture refuses unrecognized command: ' + repr(args))

    # The real guard computes the authority of the simulated controller from the view Instance.
    status = guard(view).status()
    built = {'commit': registry['engine']['commit'], 'dirty': False, 'source_sha512': 'a' * 128}
    with ExitStack() as stack:
        for target, name, value in (
                (source, 'INSTANCE', instance), (source, 'REPO', view),
                (source, 'require_controller', lambda *args, **kwargs: dict(status)),
                (source, 'require_development', lambda *args, **kwargs: None),
                (source, 'as_controller', lambda argv, *args, **kwargs: projection(argv)),
                (source, 'implementation', lambda *args, **kwargs: dict(built)),
                (runtime, 'RUN_ROOT', view / 'runtime'),
                (runtime, 'vm_update_installation_lock', nullcontext)):
            stack.enter_context(replaced(target, name, value))
        yield


def main(program):
    view = Path(os.environ['KLOKAST_ABSENCE_VIEW'])
    argv = sys.argv[1:]
    registry = json.loads((view / 'registry.json').read_text())
    engine = registry['engine']['commit']

    def record(boundary, value):
        payload = dict(boundary=boundary, program=program)
        payload.update(value)
        with Path(os.environ['KLOKAST_ABSENCE_TRACE']).open('a') as stream:
            stream.write(json.dumps(stable(payload, view), sort_keys=True) + '\n')

    def digest(value):
        return hashlib.sha512(json.dumps(stable(value, view), sort_keys=True, separators=(',', ':')).encode()).hexdigest()

    def input_digest(path):
        path = Path(path)
        files = sorted(p for p in path.rglob('*') if p.is_file()) if path.is_dir() else [path]
        value = []
        for item in files:
            relative = str(item.relative_to(path)) if path.is_dir() else item.name
            # The same input in another view has the same key.
            text = stable(item.read_bytes().decode('utf-8', 'surrogateescape'), view)
            value.append((relative, hashlib.sha512(text.encode('utf-8', 'surrogateescape')).hexdigest()))
        return digest(value)

    if program in ('doas', 'sudo'):
        raise SystemExit('absence fixture refuses privilege or credential operation: ' + repr(argv))
    if program == 'klokast-controller-guard':
        if any(value.startswith('--require-local-image') for value in argv):
            raise SystemExit('absence fixture refuses local image authority: ' + repr(argv))
        raise SystemExit(guard(view).main(argv))
    if program == 'hostname':
        print(simulated_host(view))
        return
    if program == 'git':
        if argv[:1] == ['-C']:
            argv = argv[2:]
        if argv == ['status', '--short']:
            return
        if argv == ['rev-parse', '--abbrev-ref', 'HEAD']:
            print('main')
        elif argv == ['rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{u}']:
            print('origin/main')
        elif argv in (['rev-parse', 'HEAD'], ['rev-parse', 'origin/main']):
            print(engine)
        else:
            raise SystemExit('absence fixture refuses unrecognized Git command: ' + repr(argv))
        record('approval', {'args': argv})
        return
    if program == 'platform-image-build':
        record('builder', {'args': argv})
        return
    if program == 'tailscale':
        if argv[:1] != ['ssh'] or len(argv) < 3:
            raise SystemExit('absence fixture refuses unrecognized Tailscale operation')
        content = sys.stdin.read() if not sys.stdin.isatty() else ''
        content = stable(content, view)
        record('runtime-dispatch', {'args': argv, 'stdin_sha512': hashlib.sha512(content.encode()).hexdigest()})
        return
    if program == 'ansible-playbook':
        inventories, variables, playbooks = [], [], []
        for index, arg in enumerate(argv):
            if arg in ('-i', '--inventory'):
                inventories += ['-i', argv[index + 1]]
            if arg in ('-e', '--extra-vars'):
                value = argv[index + 1]
                variables.append(Path(value[1:]).read_text() if value.startswith('@') else value)
            if arg.endswith(('.yml', '.yaml')) and '/playbooks/' in arg:
                path = Path(arg)
                playbooks.append(dict(path=str(path), sha512=hashlib.sha512(stable(path.read_text(), view).encode()).hexdigest()))
        if not inventories or not playbooks:
            raise SystemExit('absence fixture requires actual inventory and playbook inputs')
        sources = inventories[1::2]
        cache = Path(os.environ['KLOKAST_ABSENCE_CACHE'])
        cache.mkdir(exist_ok=True)
        cache_key = digest([input_digest(source) for source in sources])
        cached = cache / (cache_key + '.json')
        try:
            graph = json.loads(cached.read_text())
            # Retain the source read when an identical real parse is reused.
            source_event('inventory')
        except FileNotFoundError:
            checked = subprocess.run([os.environ['KLOKAST_ABSENCE_INVENTORY'], *inventories, '--list'],
                                     text=True, capture_output=True)
            if checked.returncode:
                import command_failure
                raise RuntimeError('inventory listing failed (' + command_failure.detail(checked) + ')')
            graph = stable(json.loads(checked.stdout), view)
            temporary = cache / (cache_key + '.' + str(os.getpid()))
            temporary.write_text(json.dumps(graph))
            os.replace(temporary, cached)
        record('runtime-dispatch', {'args': argv, 'playbooks': playbooks,
               'variables_sha512': digest(variables), 'inventory_sha512': digest(graph)})
        return
    raise SystemExit('unrecognized absence fixture program: ' + program)

