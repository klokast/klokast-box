"""Declare or remove a runner in the Instance: kk air add and kk air remove call it.

The operator confirms each change (doc/airunner.md#runner-commands). The owner of
the box then creates or removes the VM.
"""
import hashlib
import json

import air_source_change
import harness_catalog
import klokast_instance
import platform_source
import vm_lifecycle_roles as vm_roles

ChangeError = air_source_change.ChangeError
FIELDS = {'add': {'action', 'name', 'harness'}, 'remove': {'action', 'name'}}


def requested(request, instance):
    """Return (before, after): the declaration of the runner now, and after the request."""
    if not isinstance(request, dict) or set(request) != FIELDS.get(request.get('action')):
        raise ChangeError('a runner request has an action, add or remove, and a name; add also has a harness')
    name = request['name']
    selected = vm_roles.runner(name) if isinstance(name, str) else None
    if not selected or selected[0] not in instance['boxes']:
        raise ChangeError('the runner name must be BOX-air or BOX-air-SLUG of a declared box, not ' + repr(name)[:80])
    declared = instance['airunners']
    if not isinstance(declared, dict):
        raise ChangeError('the Instance still has the older list of runners; change airunners to the map of '
                          'doc/klokast-instance-specification.md#ai-runner-placement first')
    before = declared.get(name)
    if request['action'] == 'remove':
        return before, None
    after = {'harness': harness_catalog.require(request['harness']), 'privilege': 'klokast'}
    if before:
        if before['harness'] != after['harness']:
            raise ChangeError(name + ' is declared with the harness ' + before['harness'])
        return before, before
    if selected[1] != 'air':
        used = {value.get('number') for other, value in declared.items() if vm_roles.runner(other)[0] == selected[0]}
        free = [number for number in vm_roles.RUNNER_NUMBERS if number not in used]
        if not free:
            raise ChangeError(selected[0] + ' has the maximum number of additional runners: ' + str(len(vm_roles.RUNNER_NUMBERS)))
        after['number'] = free[0]
    return before, after


def prepare(request, root):
    """Return the report that the operator confirms, with its digest, for the published Instance at ROOT."""
    raw = (root / klokast_instance.INSTANCE_PATH).read_bytes()
    before, after = requested(request, json.loads(raw, object_pairs_hook=platform_source.unique))
    value = {'request': request, 'instance_sha512': hashlib.sha512(raw).hexdigest(), 'before': before, 'runner': after,
             'changed': before != after}
    value['approval'] = klokast_instance.digest(value)
    return value


def publish(request, root, approval):
    """Publish the approved declaration, or refuse it when the Instance changed after the confirmation."""
    shown = prepare(request, root)
    if shown['approval'] != approval:
        raise ChangeError('the Instance changed after the confirmation; run the command again')
    name = request['name']

    def edit(instance):
        if shown['runner'] is None:
            del instance['airunners'][name]
        else:
            instance['airunners'][name] = shown['runner']
    return air_source_change.publish_instance(root, shown, edit, 'Runner ' + request['action'] + ' ' + name)
