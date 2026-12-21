import datetime
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import ai_usage

FAKE = "FAKE-SECRET-900"


def make_stub(directory, name, body):
    path = os.path.join(directory, name)
    with open(path, "w") as handle:
        handle.write("#!/bin/sh\n" + body + "\n")
    os.chmod(path, 0o755)
    return path


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        patcher = mock.patch.dict(os.environ, {"PATH": self.dir + os.pathsep + os.environ["PATH"]})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, name, content, mode="w"):
        path = os.path.join(self.dir, name)
        with open(path, mode) as handle:
            handle.write(content)
        return path

    def fresh(self, code, timeout=60):
        prelude = "import sys; sys.path.insert(0, %r)\n" % HERE
        run = subprocess.run(
            [sys.executable, "-I", "-c", prelude + code],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return run


def gone(pid, wait=2.0):
    end = time.monotonic() + wait
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        if time.monotonic() > end:
            return False
        time.sleep(0.05)


class LoadAccounts(Base):
    def test_load_accounts_returns_tables(self):
        path = self.write(
            "a.toml", '[accounts."claude:work"]\nsecret = "item-a"\n\n[accounts."agy:default"]\n'
        )
        self.assertEqual(
            ai_usage.load_accounts(path), {"claude:work": {"secret": "item-a"}, "agy:default": {}}
        )

    def test_load_accounts_missing_file_is_empty(self):
        self.assertEqual(ai_usage.load_accounts(os.path.join(self.dir, "none.toml")), {})

    def test_load_accounts_rejects_bad_shapes(self):
        cases = {
            "invalid toml": "accounts = = 1\n",
            "accounts not a table": "accounts = []\n",
            "entry not a table": '[accounts]\n"claude:work" = "item"\n',
            "secret true": '[accounts."a:b"]\nsecret = true\n',
            "secret empty": '[accounts."a:b"]\nsecret = ""\n',
            "secret int": '[accounts."a:b"]\nsecret = 5\n',
        }
        for label, content in cases.items():
            with self.subTest(label):
                path = self.write("bad.toml", content)
                with self.assertRaises(ai_usage.AccountsError):
                    ai_usage.load_accounts(path)

    def test_load_accounts_rejects_invalid_utf8(self):
        path = self.write("bad.toml", b"\xff\xfe", mode="wb")
        with self.assertRaises(ai_usage.AccountsError):
            ai_usage.load_accounts(path)

    @unittest.skipIf(os.geteuid() == 0, "root reads anything")
    def test_load_accounts_rejects_unreadable_file(self):
        path = self.write("locked.toml", "[accounts]\n")
        os.chmod(path, 0)
        with self.assertRaises(ai_usage.AccountsError):
            ai_usage.load_accounts(path)

    def test_load_accounts_keeps_toml_types(self):
        path = self.write("a.toml", '[accounts."a:b"]\nexpires = 2026-12-19T22:00:00Z\n')
        self.assertIsInstance(ai_usage.load_accounts(path)["a:b"]["expires"], datetime.datetime)


class WithSecret(Base):
    def test_with_secret_replaces_name_with_password(self):
        table = {"secret": "item-a", "other": {"nested": 1}}
        result = ai_usage.with_secret(table, FAKE)
        self.assertEqual(result, {"secret": FAKE, "other": {"nested": 1}})
        self.assertEqual(table["secret"], "item-a")
        result["other"]["nested"] = 2
        self.assertEqual(table["other"]["nested"], 1)


class Lookup(Base):
    def test_lookup_returns_password(self):
        make_stub(self.dir, "security", "echo %s" % FAKE)
        self.assertEqual(ai_usage.lookup("x", 5)[0], FAKE)

    def test_lookup_none_for_missing_item(self):
        make_stub(self.dir, "security", "exit 44")
        self.assertIsNone(ai_usage.lookup("x", 5)[0])
        make_stub(self.dir, "security", "exit 0")
        self.assertIsNone(ai_usage.lookup("x", 5)[0])

    def test_lookup_without_security_is_none(self):
        with mock.patch.dict(os.environ, {"PATH": ""}):
            self.assertIsNone(ai_usage.lookup("x", 5)[0])

    def test_lookup_invalid_utf8_is_none(self):
        make_stub(self.dir, "security", "printf '\\377\\376'")
        self.assertIsNone(ai_usage.lookup("x", 5)[0])

    @unittest.skipUnless(sys.platform == "darwin" and os.path.exists("/usr/bin/security"), "macOS only")
    def test_real_unknown_item_is_none(self):
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
            self.assertIsNone(ai_usage.lookup("ai-usage-test-no-such-item-900", 5)[0])

    def test_lookup_text_keeps_a_failed_childs_output(self):
        make_stub(self.dir, "security", "echo %s; exit 3" % FAKE)
        self.assertEqual(ai_usage.lookup("x", 5), (None, FAKE))

    def test_lookup_drains_a_large_output(self):
        make_stub(self.dir, "security", "head -c 1000000 /dev/zero | tr '\\0' x")
        start = time.monotonic()
        password, text = ai_usage.lookup("x", 10)
        self.assertLess(time.monotonic() - start, 3)
        self.assertEqual(len(password), 1000000)

    def test_lookup_with_helper_holding_the_pipe_is_bounded(self):
        make_stub(self.dir, "security", "echo %s\nsleep 30 &\nexit 0" % FAKE)
        start = time.monotonic()
        with self.assertRaises(ai_usage.ChildTimeout):
            ai_usage.lookup("x", 0.5)
        self.assertLess(time.monotonic() - start, 3)


class RunChild(Base):
    def test_run_child_timeout_kills_closes_and_reaps(self):
        pidfile = os.path.join(self.dir, "pid")
        stub = make_stub(self.dir, "stub", "echo $$ > %s\nsleep 30 &\nexec sleep 30" % pidfile)
        recorded = []
        real = subprocess.Popen

        def spy(*args, **kwargs):
            proc = real(*args, **kwargs)
            recorded.append(proc)
            return proc

        start = time.monotonic()
        with mock.patch("subprocess.Popen", spy):
            with self.assertRaises(ai_usage.ChildTimeout) as caught:
                ai_usage.run_child([stub], 0.5)
        self.assertLess(time.monotonic() - start, 3)
        with open(pidfile) as handle:
            self.assertTrue(gone(int(handle.read())))
        child = [p for p in recorded if p.args[0] == stub][0]
        self.assertTrue(child.stdout.closed)
        self.assertIsNotNone(child.returncode)
        self.assertEqual(caught.exception.partial, b"")
        make_stub(self.dir, "again", "echo again")
        self.assertEqual(ai_usage.run_child([os.path.join(self.dir, "again")], 5), (0, b"again\n"))

    def test_run_child_decode_is_the_callers(self):
        stub = make_stub(self.dir, "stub", "echo first line")
        code, data = ai_usage.run_child([stub], 5)
        self.assertEqual((code, data), (0, b"first line\n"))
        self.assertIsInstance(data, bytes)

    def test_timeout_keeps_the_partial_bytes(self):
        stub = make_stub(self.dir, "stub", "echo %s\nsleep 30 &\nexit 0" % FAKE)
        with self.assertRaises(ai_usage.ChildTimeout) as caught:
            ai_usage.run_child([stub], 0.5)
        self.assertEqual(caught.exception.partial, (FAKE + "\n").encode())

    def test_timeout_after_stdout_closed_keeps_the_partial_bytes(self):
        stub = make_stub(self.dir, "stub", "echo %s\nexec 1>&-\nsleep 30" % FAKE)
        with self.assertRaises(ai_usage.ChildTimeout) as caught:
            ai_usage.run_child([stub], 0.5)
        self.assertEqual(caught.exception.partial, (FAKE + "\n").encode())

    def test_merge_stderr(self):
        stub = make_stub(self.dir, "stub", "echo out\necho err >&2")
        code, data = ai_usage.run_child([stub], 5, merge_stderr=True)
        self.assertEqual(sorted(data.split()), [b"err", b"out"])
        code, data = ai_usage.run_child([stub], 5)
        self.assertEqual(data, b"out\n")

    def test_launch_in_flight_at_shutdown_is_killed(self):
        self.fresh(
            """
import subprocess, threading, time
import ai_usage
ai_usage.private_group()
real = subprocess.Popen
procs = []
def slow(*a, **k):
    p = real(*a, **k)
    if a[0][0] == "sleep":
        procs.append(p)
        time.sleep(0.4)
    return p
subprocess.Popen = slow
result = {}
def run():
    try:
        ai_usage.run_child(["sleep", "600"], 30)
    except ai_usage.ChildTimeout:
        result["refused"] = True
t = threading.Thread(target=run)
t.start()
time.sleep(0.15)
start = time.monotonic()
ai_usage.reap_children()
waited = time.monotonic() - start
assert waited >= 0.15, waited
assert procs[0].poll() is not None
t.join(5)
assert result.get("refused"), result
"""
        )

    def test_launch_after_shutdown_is_refused(self):
        self.fresh(
            """
import subprocess
import ai_usage
ai_usage.private_group()
ai_usage.reap_children()
started = []
real = subprocess.Popen
def spy(*a, **k):
    started.append(a[0])
    return real(*a, **k)
subprocess.Popen = spy
try:
    ai_usage.run_child(["sleep", "600"], 5)
    raise SystemExit("not refused")
except ai_usage.ChildTimeout:
    pass
assert started == [], started
"""
        )

    def test_reap_has_one_shared_budget(self):
        self.fresh(
            """
import subprocess, threading, time
import ai_usage
ai_usage.private_group()
real = subprocess.Popen
procs = []
def spy(*a, **k):
    p = real(*a, **k)
    if a[0][0] == "sleep":
        procs.append(p)
    return p
subprocess.Popen = spy
threads = [threading.Thread(target=lambda: ai_usage.run_child(["sleep", "600"], 60), daemon=True) for _ in range(3)]
for t in threads:
    t.start()
time.sleep(0.6)
assert len(procs) == 3, len(procs)
start = time.monotonic()
ai_usage.reap_children()
assert time.monotonic() - start < 1.5
assert all(p.poll() is not None for p in procs)
"""
        )

    def test_reap_kills_registered_children_before_waiting_for_a_stuck_launch(self):
        self.fresh(
            """
import subprocess, threading, time
import ai_usage
ai_usage.private_group()
real = subprocess.Popen
procs = []
def spy(*a, **k):
    p = real(*a, **k)
    if a[0][0] == "sleep":
        procs.append(p)
        if a[0][1] == "601":
            time.sleep(5)
    return p
subprocess.Popen = spy
first = threading.Thread(target=lambda: ai_usage.run_child(["sleep", "600"], 60), daemon=True)
first.start()
time.sleep(0.4)
second = threading.Thread(target=lambda: ai_usage.run_child(["sleep", "601"], 60), daemon=True)
second.start()
time.sleep(0.4)
start = time.monotonic()
ai_usage.reap_children()
assert time.monotonic() - start < 1.5
assert procs[0].poll() is not None and procs[0].returncode is not None
"""
        )


class Redaction(Base):
    def test_redact_removes_every_occurrence(self):
        self.assertEqual(ai_usage.redact("a %s b %s" % (FAKE, FAKE), [FAKE]), "a *** b ***")

    def test_redact_ignores_empty_secret(self):
        self.assertEqual(ai_usage.redact("some text", [""]), "some text")

    def test_redact_overlapping_secrets_in_either_order(self):
        for secrets in (["FAKE-SECRET-", FAKE], [FAKE, "FAKE-SECRET-"]):
            self.assertEqual(ai_usage.redact("x %s y" % FAKE, secrets), "x *** y")
        self.assertEqual(ai_usage.redact("abcd", ["ab", "bc"]), "***d")

    def test_scrub_entry_redacts_errors_and_blocks_success_with_secret(self):
        failed = {"spec": "a:b", "ok": False, "error": "a %s\nb" % FAKE}
        self.assertEqual(ai_usage.scrub_entry(failed, [FAKE])["error"], "a ***")
        meter = {"name": FAKE, "used": 1, "limit": None, "unit": "tokens", "resets_at": None}
        success = {"spec": "a:b", "ok": True, "meters": [meter]}
        self.assertEqual(
            ai_usage.scrub_entry(success, [FAKE]),
            {"spec": "a:b", "ok": False, "error": "provider output contained a secret"},
        )
        clean = {"spec": "a:b", "ok": True, "meters": [dict(meter, name="x")]}
        self.assertEqual(ai_usage.scrub_entry(clean, [FAKE]), clean)
        self.assertEqual(ai_usage.scrub_entry(failed, []), failed)
        self.assertEqual(ai_usage.scrub_entry(clean, []), clean)

    def test_scrub_entry_without_spec_drops_no_spec_key(self):
        entry = {"ok": True, "meters": [{"name": FAKE, "unit": "usd", "resets_at": None}]}
        self.assertEqual(
            ai_usage.scrub_entry(entry, [FAKE]), {"ok": False, "error": "provider output contained a secret"}
        )

    def test_scrub_entry_finds_escaped_secrets(self):
        for secret, name in (('FAKE"SECRET\\900', 'x FAKE"SECRET\\900 y'), ("FAKE-SECRÉT-900", "FAKE-SECRÉT-900")):
            entry = {"spec": "a:b", "ok": True, "meters": [{"name": name, "unit": "usd", "resets_at": None}]}
            self.assertFalse(ai_usage.scrub_entry(entry, [secret])["ok"])


if __name__ == "__main__":
    unittest.main()
