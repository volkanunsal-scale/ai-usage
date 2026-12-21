import json
import os
import signal
import subprocess
import sys
import textwrap
import time
import unittest

from test_ai_usage import FAKE, HERE, Base, gone, make_stub

SCRIPT = os.path.join(HERE, "ai_usage.py")
AGY = (
    "def fetch(account):\n"
    "    from ai_usage import run_child\n"
    "    run_child(['agy', 'usage'], 15, merge_stderr=True)\n"
    "    return [{'name': 'a', 'used': 1, 'unit': 'tokens'}]\n"
)
PAUSE = """
import os, runpy, subprocess, sys, time
real = subprocess.Popen
def slow(*args, **kwargs):
    proc = real(*args, **kwargs)
    argv = args[0] if args else kwargs["args"]
    if argv[0] == "agy":
        time.sleep(5)
    return proc
subprocess.Popen = slow
sys.argv = [%(script)r] + %(argv)r
runpy.run_path(%(script)r, run_name="__main__")
"""


class Children(Base):
    def setUp(self):
        super().setUp()
        self.providers = os.path.join(self.dir, "providers")
        os.mkdir(self.providers)
        self.pidfile = os.path.join(self.dir, "pid")
        self.accounts_path = os.path.join(self.dir, "accounts.toml")
        self.write("accounts.toml", '[accounts."agy:default"]\n[accounts."stub:a"]\n')
        self.provider("agy", AGY)
        make_stub(self.dir, "agy", "echo $$ > %s\nexec sleep 600" % self.pidfile)

    def provider(self, name, body):
        with open(os.path.join(self.providers, name + ".py"), "w") as handle:
            handle.write(body)

    def argv(self, specs, timeout="1"):
        return ["--accounts", self.accounts_path, "--providers", self.providers, "--timeout=" + timeout, "--format", "json", *specs]

    def command(self, specs, timeout="1", **kwargs):
        return subprocess.Popen([sys.executable, "-I", SCRIPT, *self.argv(specs, timeout)], **kwargs)

    def script(self, name, source):
        path = self.write(name, textwrap.dedent(source))
        return path

    def read_pid(self, wait=5.0):
        end = time.monotonic() + wait
        while time.monotonic() < end:
            try:
                with open(self.pidfile) as handle:
                    text = handle.read().strip()
                if text:
                    return int(text)
            except (OSError, ValueError):
                pass
            time.sleep(0.05)
        self.fail("no pid file")

    def paused(self, specs, timeout="1"):
        code = PAUSE % {"script": SCRIPT, "argv": self.argv(specs, timeout)}
        path = self.script("pause.py", code)
        return subprocess.Popen([sys.executable, "-I", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_children_are_killed_at_exit(self):
        run = subprocess.run(
            [sys.executable, "-I", SCRIPT, *self.argv(["agy:default"])], capture_output=True, text=True, timeout=30
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["results"][0]["error"], "timeout")
        self.assertTrue(gone(self.read_pid()))

    def test_children_are_killed_when_output_pipe_is_closed(self):
        proc = self.command(["agy:default"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        proc.stdout.close()
        self.assertEqual(proc.wait(timeout=30), 1)
        self.assertTrue(gone(self.read_pid()))

    def test_agy_shares_the_runners_child_list(self):
        self.provider(
            "stub",
            "import sys\ndef fetch(account):\n    import ai_usage\n"
            "    return [{'name': str(ai_usage is sys.modules['__main__']), 'used': 1, 'unit': 'tokens'}]\n",
        )
        run = subprocess.run(
            [sys.executable, "-I", SCRIPT, *self.argv(["stub:a"], "5")], capture_output=True, text=True, timeout=30
        )
        self.assertEqual(json.loads(run.stdout)["results"][0]["meters"][0]["name"], "True")

    def test_cli_exit_during_a_paused_launch_kills_the_child(self):
        start = time.monotonic()
        proc = self.paused(["agy:default"])
        proc.communicate(timeout=30)
        self.assertLess(time.monotonic() - start, 4.5)
        self.assertTrue(gone(self.read_pid(), 1.5))

    def test_sigint_kills_an_unregistered_child(self):
        proc = self.paused(["agy:default"], "30")
        pid = self.read_pid()
        os.kill(proc.pid, signal.SIGINT)
        proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 130)
        self.assertTrue(gone(pid, 3))

    def test_command_stays_in_the_callers_group(self):
        sleeper = os.path.join(self.dir, "sleeper")
        self.provider(
            "stub",
            "def fetch(account):\n    from ai_usage import run_child\n"
            "    run_child(['sh', '-c', 'sleep 600 & echo $! > %s; wait'], 30)\n    return []\n" % sleeper,
        )
        proc = self.command(["stub:a"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.assertEqual(os.getpgid(proc.pid), os.getpgrp())
        proc.communicate(timeout=30)
        with open(sleeper) as handle:
            self.assertTrue(gone(int(handle.read())))

    def test_pipeline_consumer_gets_the_full_json(self):
        self.provider("stub", "def fetch(a):\n    return [{'name': 'm', 'used': 1, 'unit': 'tokens'}]\n")
        line = "%s -I %s %s | %s -c 'import json, sys; json.load(sys.stdin)'; echo \"${PIPESTATUS[@]}\"" % (
            sys.executable,
            SCRIPT,
            " ".join(self.argv(["stub:a"], "5")),
            sys.executable,
        )
        run = subprocess.run(["bash", "-c", line], capture_output=True, text=True, timeout=30)
        self.assertEqual(run.stdout.strip(), "0 0", run.stderr)

    def test_child_ignoring_signals_is_killed(self):
        make_stub(self.dir, "agy", "trap '' HUP INT TERM\necho $$ > %s\nwhile true; do sleep 1; done" % self.pidfile)
        run = subprocess.run(
            [sys.executable, "-I", SCRIPT, *self.argv(["agy:default"])], capture_output=True, text=True, timeout=30
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(gone(self.read_pid()))

    def test_exit_status_is_returned_directly(self):
        run = subprocess.run(
            [sys.executable, "-I", SCRIPT, "bad spec"], capture_output=True, text=True, timeout=30
        )
        self.assertEqual(run.returncode, 2)

    def run_script(self, source, timeout=30):
        path = self.script("run.py", "import sys\nsys.path.insert(0, %r)\n" % HERE + textwrap.dedent(source))
        return subprocess.run([sys.executable, "-I", path], capture_output=True, text=True, timeout=timeout)

    def test_group_start_failure_is_a_clean_exit(self):
        run = self.run_script(
            """
            import subprocess
            import ai_usage
            def refuse(*a, **k):
                raise OSError("no")
            subprocess.Popen = refuse
            sys.exit(ai_usage.main(%r))
            """
            % self.argv(["stub:a"])
        )
        self.assertEqual(run.returncode, 1)
        self.assertIn("ai-usage: cannot start a process group", run.stderr)
        self.assertEqual(run.stdout, "")

    def test_harness_timeout_kill_leaves_nothing_running(self):
        proc = self.command(["agy:default"], "30", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        child = self.read_pid()
        group = os.getpgid(child)
        self.assertNotEqual(group, os.getpgrp())
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait()
        self.assertTrue(gone(group, 3))
        self.assertTrue(gone(child, 3))

    def test_holder_start_interruption_leaves_no_holder(self):
        holderfile = os.path.join(self.dir, "holder")
        code = """
        import os, runpy, subprocess, sys, time
        real = subprocess.Popen
        def slow(*args, **kwargs):
            proc = real(*args, **kwargs)
            argv = args[0] if args else kwargs["args"]
            if argv[0] == sys.executable:
                with open(%r, "w") as handle:
                    handle.write(str(proc.pid))
                time.sleep(5)
            return proc
        subprocess.Popen = slow
        sys.argv = [%r] + %r
        runpy.run_path(%r, run_name="__main__")
        """ % (holderfile, SCRIPT, self.argv(["agy:default"], "30"), SCRIPT)
        path = self.script("holder.py", code)
        proc = subprocess.Popen([sys.executable, "-I", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        end = time.monotonic() + 10
        while not os.path.exists(holderfile) and time.monotonic() < end:
            time.sleep(0.05)
        time.sleep(0.2)
        with open(holderfile) as handle:
            holder = int(handle.read())
        os.kill(proc.pid, signal.SIGINT)
        proc.wait(timeout=10)
        self.assertTrue(gone(holder, 3))

    def test_child_paused_before_descriptor_closure_dies_with_the_command(self):
        holderfile = os.path.join(self.dir, "holder")
        code = """
        import os, runpy, subprocess, sys, time
        real = subprocess.Popen
        def pre():
            with open(%r, "w") as handle:
                handle.write(str(os.getpid()))
            time.sleep(5)
        def patched(*args, **kwargs):
            argv = args[0] if args else kwargs["args"]
            if argv[0] == "agy":
                kwargs["preexec_fn"] = pre
            proc = real(*args, **kwargs)
            return proc
        subprocess.Popen = patched
        sys.argv = [%r] + %r
        runpy.run_path(%r, run_name="__main__")
        """ % (self.pidfile, SCRIPT, self.argv(["agy:default"], "30"), SCRIPT)
        path = self.script("pre.py", code)
        proc = subprocess.Popen([sys.executable, "-I", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        child = self.read_pid()
        group = os.getpgid(child)
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait()
        self.assertTrue(gone(child, 3))
        self.assertTrue(gone(group, 3))

    def test_kill_group_failure_leaves_the_watcher_to_finish(self):
        run = self.run_script(
            """
            import os, subprocess, time
            import ai_usage
            group = ai_usage.private_group()
            second = subprocess.Popen(["sleep", "600"], process_group=group)
            print(group, second.pid, flush=True)
            def refuse(*a):
                raise PermissionError("no")
            os.killpg = refuse
            start = time.monotonic()
            ai_usage.kill_group()
            assert time.monotonic() - start < 0.5
            os.kill(group, 0)
            os.kill(second.pid, 0)
            os._exit(0)
            """
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        group, second = (int(x) for x in run.stdout.split())
        self.assertTrue(gone(group, 3))
        self.assertTrue(gone(second, 3))

    def test_holder_registration_failure_is_a_clean_exit(self):
        for holder, limit in (("import sys; sys.exit(1)", 4), ("import time; time.sleep(60)", 4)):
            with self.subTest(holder):
                start = time.monotonic()
                run = self.run_script(
                    """
                    import ai_usage
                    ai_usage.HOLDER = %r
                    sys.exit(ai_usage.main(%r))
                    """
                    % (holder, self.argv(["stub:a"]))
                )
                self.assertLess(time.monotonic() - start, limit)
                self.assertEqual(run.returncode, 1, run.stderr)
                self.assertIn("ai-usage: cannot start a process group", run.stderr)
                self.assertEqual(run.stdout, "")

    def test_private_group_works_with_a_high_descriptor(self):
        run = self.run_script(
            """
            import os, resource
            import ai_usage
            soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            resource.setrlimit(resource.RLIMIT_NOFILE, (min(hard, 4096), hard))
            keep = []
            while True:
                fd = os.dup(0)
                if fd > 1100:
                    os.close(fd)
                    break
                keep.append(fd)
            group = ai_usage.private_group()
            os.kill(group, 0)
            print("ok", flush=True)
            os._exit(0)
            """
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip(), "ok")

    def test_timeout_after_stdout_closed_is_scrubbed_end_to_end(self):
        make_stub(self.dir, "security", "echo %s\nexec 1>&-\nsleep 30" % FAKE)
        self.provider("withkey", "def fetch(a):\n    return [{'name': 'm', 'used': 1, 'unit': 'tokens'}]\n")
        self.provider(
            "name", "def fetch(a):\n    return [{'name': %r, 'used': 1, 'unit': 'tokens'}]\n" % FAKE
        )
        self.write("accounts.toml", '[accounts."withkey:a"]\nsecret = "item-a"\n[accounts."name:a"]\n')
        run = subprocess.run(
            [sys.executable, "-I", SCRIPT, *self.argv(["withkey:a", "name:a"])], capture_output=True, text=True, timeout=30
        )
        out = json.loads(run.stdout)["results"]
        self.assertEqual(out[1]["error"], "provider output contained a secret")


if __name__ == "__main__":
    unittest.main()
