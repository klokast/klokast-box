"""A busy installation lock names its holder (AGENTS.md, Clear errors)."""
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
import platform_resource_runtime as runtime


class LockHolderTests(unittest.TestCase):
    def test_a_held_lock_names_the_process_and_its_command(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'operation.lock'
            path.touch()
            holder = subprocess.Popen([sys.executable, '-c', 'import fcntl,sys,time\n'
                                       'f=open(sys.argv[1]);fcntl.flock(f,fcntl.LOCK_EX);print("held",flush=True);time.sleep(60)',
                                       str(path)], stdout=subprocess.PIPE, text=True)
            self.addCleanup(holder.wait)
            self.addCleanup(holder.kill)
            self.assertEqual(holder.stdout.readline().strip(), 'held')
            with path.open() as stream:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                name = runtime.lock_holder(os.fstat(stream.fileno()))
            self.assertRegex(name, r'^process ' + str(holder.pid) + r' \(.*python.*time\.sleep\(60\)')
            other = Path(temporary) / 'other'
            other.touch()
            self.assertEqual(runtime.lock_holder(other.stat()), 'no holder is listed in /proc/locks')

    def test_an_unreadable_lock_list_keeps_its_native_error(self):
        name = runtime.lock_holder(os.stat(__file__), locks=Path('/nonexistent/locks'))
        self.assertIn("cannot name the holder from /nonexistent/locks: [Errno 2] No such file or directory", name)


if __name__ == '__main__':
    unittest.main()
