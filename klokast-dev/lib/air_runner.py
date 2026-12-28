"""Add and remove an AI runner: kk air add and kk air remove (doc/airunner.md#runner-commands)."""
import argparse
import json
import shlex
import subprocess

import air
import connector_client as connectors
import harness_catalog
import platform_client as client
import vm_lifecycle_roles as vm_roles

AIRUNNER = client.REMOTE_REPO + '/ansible/bin/airunner'
CONNECTOR = client.REMOTE_REPO + '/ansible/bin/platform-connector'
# The removal waits for the VM to stop and for the Tailnet to show it offline, then reconciles the router.
REMOVE_SECONDS = 1800


def target(args):
    """Return the owner controller of the box of the runner."""
    selected = vm_roles.runner(args.name)
    boxes = client.declared_boxes(args.instance)
    if not selected or selected[0] not in boxes:
        raise ValueError('the runner name must be BOX-air or BOX-air-SLUG of a declared box (%s), not %r' % (', '.join(boxes), args.name[:63]))
    return client.authority(args.instance)['owners'][selected[0]]


def inspect(instance, request):
    owner = client.authority(instance)['platform_owner']
    data = json.dumps(request).encode()
    return owner, data, client.remote('smith', owner + '-ops', [CONNECTOR, 'airunner-inspect'], data=data, timeout=120)


def publish(instance, owner, data, report):
    connectors.publish(instance, owner, [CONNECTOR, 'airunner-publish', '--approval', report['approval']], data)


def add(args):
    owner = target(args)
    harness = harness_catalog.harness(args.harness)
    repos = [connectors.repository_name(value) for value in dict.fromkeys(args.repos)]
    for repository in repos:
        if json.loads(connectors.gh('api', 'repos/' + repository))['permissions'].get('admin') is not True:
            raise RuntimeError('your GitHub login has no admin right on ' + repository + ', so it cannot add a deploy key there')
    platform_owner, data, report = inspect(args.instance, {'action': 'add', 'name': args.name, 'harness': args.harness})
    if not report['changed']:
        raise RuntimeError('%s is declared already. Create or update it with `kk update %s`. Give it a repository with '
                           '`kk connector repo grant OWNER/NAME --runner %s`' % (args.name, args.name, args.name))
    client.remote('smith', owner + '-ops', [AIRUNNER, 'check', '--name', args.name], timeout=240, last_json=True)
    print('Add the AI runner ' + args.name)
    client.bullet('Harness: %s (%s); you log in on the runner one time' % (harness['name'], harness['provider']))
    client.bullet('Tailnet: tag:airunner, with a terminal as smith on each controller, so root access to the Platform')
    client.bullet('GitHub: push to klokast/klokast-box with a deploy key of this runner')
    for repository in repos:
        client.bullet('GitHub: push to %s with a deploy key titled "%s"' % (repository, connectors.KEY_TITLE % args.name))
    if not connectors.confirm('Give this access and create the runner?'):
        print('Nothing was changed.')
        return 1
    publish(args.instance, platform_owner, data, report)
    air.forget_host(args.name)
    grants = ['`kk connector repo grant %s --runner %s`' % (repository, args.name) for repository in repos]
    code = client.image_update(argparse.Namespace(instance=args.instance, target=args.name, detach=args.detach))
    if code or args.detach:
        steps = (['`kk update ' + args.name + '`'] if code else ['wait until `kk status ' + args.name + '` shows the runner']) + grants
        print(args.name + ' is declared. To finish: ' + ', then '.join(steps) + '.')
        return code
    for index, repository in enumerate(repos):
        try:
            connectors.grant_key(repository, args.name)
        except (RuntimeError, ValueError, subprocess.SubprocessError) as error:
            raise RuntimeError('%s runs, but it has no push access to %s: %s. Give it with %s' % (
                args.name, repository, error, ', then '.join(grants[index:]))) from error
    print('%s is ready. Connect with `kk air %s`, then log in to %s.' % (args.name, args.name, harness['name']))
    return 0


def inventory(name):
    """Return what the runner reports, or its error text."""
    argv = [*air.SSH, 'agent@' + name, shlex.join(['python3', '-I', '-B', connectors.RUNNER_TOOL, 'inventory'])]
    try:
        air.learn_host(name)
        result = subprocess.run(argv, capture_output=True, text=True, timeout=180)
        if result.returncode:
            return None, result.stderr.strip()[-1500:] or 'exit status %d without error text' % result.returncode
        value = json.loads(result.stdout)
        return {'repositories': [connectors.repository_name(v) for v in value['repositories']], 'unpushed': dict(value['unpushed'])}, None
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        return None, str(error)


def remove(args):
    owner = target(args)
    title = connectors.KEY_TITLE % args.name
    platform_owner, data, report = inspect(args.instance, {'action': 'remove', 'name': args.name})
    found, error = inventory(args.name)
    print('Remove the AI runner ' + args.name + ('' if report['changed'] else ', which the Instance does not declare: this finishes an earlier removal'))
    if error:
        client.bullet('The runner does not list its work and its keys: ' + error)
        client.bullet('Afterwards, delete each deploy key titled "%s" in the GitHub repositories that you gave to this runner.' % title)
    for clone, text in sorted((found or {'unpushed': {}})['unpushed'].items()):
        client.bullet('Not pushed: %s: %s' % (clone, text))
    # Without a declaration, an earlier removal passed this check.
    if (error or found['unpushed']) and report['changed'] and not args.discard:
        print('Nothing was changed. Push this work, or accept its loss with `kk air remove %s --discard`.' % args.name)
        return 1
    client.bullet('Deleted: the VM, its data disk with the home of agent (logins, discussions, work), and its Tailnet device')
    for repository in ['klokast/klokast-box'] + (found or {'repositories': []})['repositories']:
        client.bullet('Deleted: its deploy key of ' + repository)
    if input('Type %s to delete it: ' % args.name).strip() != args.name:
        print('Nothing was changed.')
        return 1
    if report['changed']:
        publish(args.instance, platform_owner, data, report)
    try:
        for repository in (found or {'repositories': []})['repositories']:
            for key in connectors.deploy_keys(repository, title):
                connectors.gh('api', '--method', 'DELETE', 'repos/%s/keys/%d' % (repository, key['id']))
            client.bullet('%s: the deploy key of %s is deleted' % (repository, args.name))
        client.remote('smith', owner + '-ops', [AIRUNNER, 'remove', '--name', args.name], timeout=REMOVE_SECONDS, last_json=True, show=True)
    except (RuntimeError, ValueError, subprocess.SubprocessError) as failure:
        raise RuntimeError('the Instance no longer declares %s, but the removal stopped: %s. When the cause is gone, finish it with '
                           '`kk air remove %s`' % (args.name, failure, args.name)) from failure
    air.forget_host(args.name)
    print(args.name + ' is removed.')
    return 0
