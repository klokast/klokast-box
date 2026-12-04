"""Publish the task that a playbook starts into the progress file of the calling job.

A controller job names its progress file in KLOKAST_PROGRESS (platform_maintenance.progress).
This plugin adds the current task to the stage there, so `kk update` can show where a long
stage is. Without KLOKAST_PROGRESS, or without a published stage, the plugin does nothing.
Progress is only a display aid: a write failure never changes the playbook result.
"""
import json
import os
from pathlib import Path
import tempfile
import time

from ansible.plugins.callback import CallbackBase

# The bound of a task name in the progress file.
TASK_TEXT = 200


class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = 'notification'
    CALLBACK_NAME = 'klokast_progress'
    CALLBACK_NEEDS_ENABLED = True

    def v2_playbook_on_task_start(self, task, is_conditional):
        self.publish(task)

    def v2_playbook_on_handler_task_start(self, task):
        self.publish(task)

    def publish(self, task):
        value = os.environ.get('KLOKAST_PROGRESS')
        if not value: return
        path = Path(value);temporary = None
        try:
            record = json.loads(path.read_text())
            # Only the job publishes stages; a new stage removes the task of the previous one.
            if not isinstance(record, dict) or not record.get('progress'): return
            record.update(task=' '.join(task.get_name().split())[:TASK_TEXT], task_at=time.time())
            # The job waits for this playbook, so no stage write runs between the read and the replace.
            with tempfile.NamedTemporaryFile(mode='w', prefix='.record-', dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(json.dumps(record, sort_keys=True, separators=(',', ':')) + '\n')
            temporary.replace(path);temporary = None
        except FileNotFoundError:
            return  # The job has not published a stage yet.
        except (OSError, ValueError) as error:
            self._display.warning('cannot publish the task to ' + value + ': ' + str(error))
        finally:
            if temporary: temporary.unlink(missing_ok=True)
