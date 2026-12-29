"""Check one commit of a connector repository without a box, with the code of the controllers.

A maintainer runs connector-check before a release: a refused manifest otherwise shows only when
the family admin runs kk connector. See doc/connectors.md#check-a-connector.
"""
import argparse
import contextlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys

import appliance_build
import command_failure
import connector_change
import connector_source
import klokast_instance
import platform_resource_compiler
sys.path.append(str(appliance_build.FILES))
import app_image

REPO = Path(__file__).resolve().parents[2]
SOURCE = {'repository': 'https://example.com/check/connector'}
BOXES = {'single-box': ['boxa'], 'active-passive': ['boxa', 'boxb'], 'multi-box': ['boxa', 'boxb']}
SHELL = re.compile(rb'#! ?(/bin/sh|/sbin/openrc-run)\s')


class CheckError(RuntimeError):
    pass


def fields_to_leave_out(value):
    """The deprecated fields that a manifest still has; the schema marks them."""
    schema = json.loads((REPO / klokast_instance.MANIFEST_SCHEMA).read_text())
    names = {name for part in (schema, *schema['$defs'].values()) for name, field in part.get('properties', {}).items()
             if field.get('deprecated')}
    entries = [value, *(entry for section in value['resources'].values() for entry in section)]
    return sorted({name for entry in entries for name in entry if name in names})


def parameter_sets(manifest):
    """Feature values that together use each value of each feature: the first ones, each other one alone, the last ones."""
    choices = {}
    for feature in manifest.get('features') or ():
        # The check cannot invent a text; the family admin gives it.
        choices[feature['id']] = {'boolean': lambda f: [False, True], 'enum': lambda f: f['values'], 'text': lambda f: [],
                                  'integer': lambda f: [f['minimum'], f['maximum']]}[feature['type']](feature)
    choices = {name: values for name, values in choices.items() if values}
    first = {name: values[0] for name, values in choices.items()}
    sets = [first, *(dict(first, **{name: value}) for name, values in choices.items() for value in values[1:]),
            {name: values[-1] for name, values in choices.items()}]
    return [value for index, value in enumerate(sets) if value not in sets[:index]]


def declaration(manifest, commit, features):
    """An Instance with this application on boxes that have each capability."""
    boxes = {box: {'connectivity': sorted(klokast_instance.CAPABILITIES.values()), 'rg-lan': {'ipv4-cidr': '192.168.1.0/24'},
                   'routing-profile': {'bootstrap-dns': ['9.9.9.9', '1.1.1.1']}} for box in ('boxa', 'boxb')}
    instance = {'boxes': boxes, 'airunners': {}, 'apps': {}}
    name = manifest['app']
    placement = BOXES[connector_change.manifest_mode(manifest)]
    request = {'action': 'add', 'name': name, 'boxes': placement, 'commit': commit, **SOURCE}
    after = connector_change.requested(request, instance, lambda *_: manifest)[0]
    if features:
        after['features'] = features
    devices = [entry['id'] for entry in manifest['resources'].get('compute') or () if entry['type'] == 'managed_iot_device']
    if devices:
        after['devices'] = {device: {box: {'hostname': box + '-iot-' + device, 'ipv4-address': '192.168.150.%d' % (100 + index),
                                           'mac': '02:00:00:00:00:%02x' % index} for box in placement}
                            for index, device in enumerate(devices)}
    instance['apps'][name] = after
    return instance


def compile_plan(manifest, text, commit, features):
    """Compile as the platform owner does, with this commit in place of a controller copy."""
    messages, copy_text = io.StringIO(), connector_source.copy_text
    connector_source.copy_text = lambda app, source: text
    try:
        with contextlib.redirect_stderr(messages):
            registry = klokast_instance.resolve_registry({'instance': declaration(manifest, commit, features)})
            return platform_resource_compiler.compile_registry(
                Path('connector-check'), [], repo_root=REPO, registry_input={**registry, 'registry_path': 'connector-check'})
    except SystemExit as error:
        shown = ', '.join('%s=%s' % (name, json.dumps(value)) for name, value in features.items()) or 'none'
        raise CheckError('the resource compiler refuses the manifest with the parameters ' + shown + ': ' +
                         command_failure.redact(messages.getvalue().strip())) from error
    finally:
        connector_source.copy_text = copy_text


def check_files(repository, source, spec):
    """Check the recipe files of the VM as the image build does, and the syntax of each shell script.

    Return the files that delete the filter of the Platform.
    """
    entries = spec['image'].get('files', ())
    contents = connector_source.recipe_files(repository, source, [entry['source'] for entry in entries])
    config = {'hostname': spec['node_hostname'], 'network_interfaces': '', 'gateway': '', 'tailscale_port': 0, 'dns_name': '', 'tag': '', 'lan_subnet': '',
              'role': '', 'peer': '', 'devices': {}, 'exit_node': spec['exit_node'], 'service': spec['image']['service'],
              'data_dir': '', 'features': spec.get('features', {}), 'containers': spec['image'].get('containers', []),
              'operations': [], 'tailnet_ports': [], 'lan_ports': [],
              'operation_program': spec['image'].get('operation_program')}
    platform_files = app_image.base_files(config, appliance_build.FILES)
    for entry, content in zip(entries, contents):
        app_image.refuse_platform_target(entry['target'], platform_files)
        if SHELL.match(content):
            result = subprocess.run(['sh', '-n'], input=content, capture_output=True)
            if result.returncode:
                raise CheckError(entry['source'] + ' is not a valid shell script: ' + command_failure.detail(
                    subprocess.CompletedProcess(result.args, result.returncode, '', result.stderr.decode(errors='replace'))))
    return sorted({entry['source'] for entry, content in zip(entries, contents)
                   if re.search(rb'^\s*(nft )?flush ruleset', content, re.MULTILINE)})


def git(repository, *arguments):
    result = connector_source.git(repository, *arguments)
    if result.returncode:
        raise CheckError('git ' + arguments[0] + ' in ' + str(repository) + ': ' + command_failure.detail(result))
    return result.stdout.strip()


def check(repository, revision='HEAD'):
    """Return the lines to show; an error names the first fault."""
    commit = git(repository, 'rev-parse', '--verify', revision + '^{commit}')
    source = {**SOURCE, 'commit': commit}
    text = connector_source.committed_manifest(repository, source)
    raw = klokast_instance.read_manifest(text, commit)
    name = raw.get('app')
    if not isinstance(name, str) or not klokast_instance.IDENTIFIER.fullmatch(name):
        raise CheckError(connector_source.MANIFEST + ' has no valid `app`')
    manifest = klokast_instance.connector_manifest(name, text, commit)
    sets = parameter_sets(manifest)
    for features in sets:
        plan = compile_plan(manifest, text, commit, features)
    flushing = [name for spec in plan['app_vm_specs'][:1] for name in check_files(repository, source, spec)]
    lines = ['The commit %s of %s satisfies the manifest interface; compiled with %d set%s of parameters.' % (
        commit, name, len(sets), '' if len(sets) == 1 else 's'), '', 'The family admin approves:']
    lines += ['  ' + line for line in connector_change.capabilities(manifest)]
    old = fields_to_leave_out(raw)
    if old:
        lines += ['', 'Leave out these fields; a later release refuses them: ' + ', '.join(old)]
    if flushing:
        lines += ['', 'Remove `flush ruleset`: it deletes the filter of the Platform: ' + ', '.join(flushing)]
    if git(repository, 'status', '--porcelain'):
        lines += ['', 'The working tree has changes that are not in this commit.']
    return lines + ['', 'Not checked: the signature, the Alpine packages, the nftables rules, and the start of the service.']


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('repository', type=Path, help='a clone of the connector repository')
    parser.add_argument('revision', nargs='?', default='HEAD', help='the commit to check (default: HEAD)')
    args = parser.parse_args(argv)
    try:
        print('\n'.join(check(args.repository.resolve(), args.revision)))
    except (CheckError, connector_change.ChangeError, connector_source.ConnectorError, klokast_instance.InstanceError,
            RuntimeError, OSError) as error:
        print('connector-check: ' + command_failure.exception(error), file=sys.stderr)
        return 1
    return 0
