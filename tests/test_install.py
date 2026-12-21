import contextlib
import io
import os
import tempfile
import unittest

import install

SCRIPT = "/somewhere/ai_usage.py"


class Install(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        self.home = tmp.name
        self.dest = os.path.join(self.home, ".local", "bin", "ai-usage")

    def prepare(self):
        os.makedirs(os.path.dirname(self.dest))

    def test_install_twice_succeeds(self):
        self.assertEqual(install.install(self.home, SCRIPT), 0)
        self.assertEqual(install.install(self.home, SCRIPT), 0)
        self.assertEqual(os.readlink(self.dest), SCRIPT)
        self.assertTrue(os.path.isdir(os.path.join(self.home, ".config", "ai-usage")))

    def test_install_refuses_collisions(self):
        self.prepare()
        target = os.path.join(self.home, "target")
        os.mkdir(target)
        cases = {}
        cases["file"] = lambda: open(self.dest, "w").write("keep me")
        cases["dangling"] = lambda: os.symlink(os.path.join(self.home, "missing"), self.dest)
        cases["dir"] = lambda: os.mkdir(self.dest)
        cases["dirlink"] = lambda: os.symlink(target, self.dest)
        for label, make in cases.items():
            with self.subTest(label):
                if os.path.lexists(self.dest):
                    if os.path.isdir(self.dest) and not os.path.islink(self.dest):
                        os.rmdir(self.dest)
                    else:
                        os.unlink(self.dest)
                make()
                before = os.readlink(self.dest) if os.path.islink(self.dest) else None
                self.assertEqual(install.install(self.home, SCRIPT), 1)
                if before is not None:
                    self.assertEqual(os.readlink(self.dest), before)
                self.assertEqual(os.listdir(target), [])
                if os.path.isdir(self.dest) and not os.path.islink(self.dest):
                    self.assertEqual(os.listdir(self.dest), [])
                if label == "file":
                    with open(self.dest) as handle:
                        self.assertEqual(handle.read(), "keep me")

    def test_install_link_to_other_script_refused(self):
        self.prepare()
        os.symlink("/elsewhere/ai_usage.py", self.dest)
        self.assertEqual(install.install(self.home, SCRIPT), 1)
        self.assertEqual(os.readlink(self.dest), "/elsewhere/ai_usage.py")

    def test_message_names_the_path(self):
        self.prepare()
        open(self.dest, "w").close()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            install.install(self.home, SCRIPT)
        self.assertIn(self.dest, buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
