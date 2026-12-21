import fcntl
import io
import json
import os
import pty
import select
import subprocess
import sys
import termios
import textwrap
import time
import unittest
from unittest import mock

import ai_usage
from test_ai_usage import FAKE, HERE, Base, gone, make_stub

SCRIPT = os.path.join(HERE, "ai_usage.py")
REPLY = os.path.join(HERE, "tests", "fixtures", "fixtures_reply.py")
PROMPT = "[y/N] "
METER = {"name": "m", "used": 1, "limit": 4, "unit": "tokens", "resets_at": None}
EXPIRING = (
    "import os\n"
    "from ai_usage import LoginExpired\n"
    "def fetch(a):\n"
    "    open(%r, 'a').write('x\\n')\n"
    "    if os.path.exists(%r):\n"
    "        return [%r]\n"
    "    raise LoginExpired('claude login expired')\n"
)


def answer(spec="stub:one", **changes):
    body = {"entry": {"spec": spec, "ok": True, "meters": [METER]}, "hinted": False, "secrets": []}
    body.update(changes)
    return json.dumps(body).encode()


def block_lines(text):
    return text.replace("\r", "").split("\n")


class AskBase(Base):
    def setUp(self):
        super().setUp()
        self.providers = self.path("providers")
        os.mkdir(self.providers)
        self.accounts_path = self.path("accounts.toml")

    def path(self, name):
        return os.path.join(self.dir, name)

    def provider(self, name, body):
        with open(os.path.join(self.providers, name + ".py"), "w") as handle:
            handle.write(body)

    def expiring(self, name="stub", marker=None):
        self.provider(name, EXPIRING % (self.path(name + ".calls"), marker or self.path(name + ".marker"), METER))

    def calls(self, name="stub"):
        try:
            with open(self.path(name + ".calls")) as handle:
                return len(handle.read().splitlines())
        except FileNotFoundError:
            return 0

    def accounts(self, tables):
        lines = []
        for spec, table in tables.items():
            lines.append('[accounts."%s"]' % spec)
            for key, value in table.items():
                lines.append("%s = %s" % (key, value))
        with open(self.accounts_path, "w") as handle:
            handle.write("\n".join(lines) + "\n")

    def hook(self, body, name="hook.sh"):
        return '["%s"]' % make_stub(self.dir, name, body)

    def renewing(self, name="stub", line="HOOK-RAN"):
        return self.hook("echo %s\ntouch %s" % (line, self.path(name + ".marker")), name + "-hook.sh")

    def ask(self, name="stub", spec=None, **extra):
        table = {"login": self.renewing(name), "login_auto": '"ask"'}
        table.update(extra)
        return {spec or name + ":one": table}

    def argv(self, specs, extra=(), flags=("-I",), accounts=None, providers=None):
        return [
            sys.executable,
            *flags,
            SCRIPT,
            accounts or "--accounts=" + self.accounts_path,
            providers or "--providers=" + self.providers,
            "--timeout=10",
            "--color=never",
            *extra,
            *specs,
        ]

    def converse(self, argv, answers=(), stdin_tty=True, stdout_tty=True, env=None, cwd=None, timeout=60, session=False):
        master, slave = pty.openpty()
        self.addCleanup(lambda: os.close(master) if self._open(master) else None)
        proc = subprocess.Popen(
            argv,
            stdin=slave if stdin_tty else subprocess.DEVNULL,
            stdout=slave if stdout_tty else subprocess.PIPE,
            stderr=slave if stdout_tty else subprocess.PIPE,
            env=env,
            cwd=cwd,
            close_fds=True,
            preexec_fn=(lambda: (os.setsid(), fcntl.ioctl(0, termios.TIOCSCTTY, 0))) if session else None,
        )
        os.close(slave)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        if not stdout_tty:
            out, err = proc.communicate(timeout=timeout)
            return out.decode(), proc.returncode, err.decode()
        output = b""
        sent = 0
        end = time.monotonic() + timeout
        alive = True
        pending = list(answers)
        while alive and time.monotonic() < end:
            ready, _, _ = select.select([master], [], [], 0.1)
            if ready:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    data = b""
                if not data:
                    alive = False
                    break
                output += data
            if pending and output.count(PROMPT.encode()) > sent:
                os.write(master, pending.pop(0))
                sent += 1
        code = proc.wait(timeout=max(1.0, end - time.monotonic()))
        return output.decode(errors="replace").replace("\r\n", "\n"), code

    def _open(self, fd):
        try:
            os.fstat(fd)
            return True
        except OSError:
            return False


class Flow(AskBase):
    def test_yes_in_any_form_runs_the_hook_and_prints_a_second_block(self):
        for reply in (b"y\n", b"Y\n", b"yes\n", b"YeS\n"):
            with self.subTest(reply=reply):
                for name in ("stub.calls", "stub.marker"):
                    if os.path.exists(self.path(name)):
                        os.remove(self.path(name))
                self.expiring()
                self.accounts(self.ask())
                out, code = self.converse(self.argv(["stub:one"]), [reply])
                self.assertEqual(code, 0, out)
                report = out.index("stub:one\n  \u2717 claude login expired; run: ai-usage login stub:one")
                prompt = out.index("Log in to stub:one now? [y/N] ")
                hook = out.index("HOOK-RAN")
                second = out.index("stub:one\n  m", hook)
                self.assertLess(report, prompt)
                self.assertLess(prompt, hook)
                self.assertLess(hook, second)
                self.assertEqual(self.calls(), 2)

    def test_the_report_children_are_gone_before_the_prompt(self):
        pidfile = self.path("pid")
        self.provider(
            "stub",
            "import ai_usage\nfrom ai_usage import LoginExpired\n"
            "def fetch(a):\n"
            "    ai_usage.run_child(['sh', '-c', 'sleep 60 >/dev/null 2>&1 & echo $! > %s'], 5)\n"
            "    raise LoginExpired('claude login expired')\n" % pidfile,
        )
        self.accounts(self.ask())
        master, slave = pty.openpty()
        proc = subprocess.Popen(self.argv(["stub:one"]), stdin=slave, stdout=slave, stderr=slave)
        os.close(slave)
        self.addCleanup(os.close, master)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        seen = b""
        end = time.monotonic() + 30
        while PROMPT.encode() not in seen and time.monotonic() < end:
            if select.select([master], [], [], 0.2)[0]:
                seen += os.read(master, 65536)
        self.assertIn(PROMPT.encode(), seen)
        with open(pidfile) as handle:
            self.assertTrue(gone(int(handle.read())))
        os.write(master, b"n\n")
        proc.wait(timeout=30)

    def test_no_question_when_piped_closed_or_json(self):
        self.expiring()
        shapes = (
            ("stdout piped", {"stdout_tty": False}, ()),
            ("stdin closed", {"stdin_tty": False}, ()),
            ("json", {}, ("--format=json",)),
        )
        for label, kwargs, extra in shapes:
            self.accounts({"stub:one": {"login": self.renewing(), "login_auto": "false"}})
            plain = self.converse(self.argv(["stub:one"], extra), [], **kwargs)
            self.accounts(self.ask())
            asked = self.converse(self.argv(["stub:one"], extra), [], **kwargs)
            with self.subTest(label):
                self.assertEqual(asked[0], plain[0])
                self.assertNotIn(PROMPT, asked[0])
                self.assertFalse(os.path.exists(self.path("stub.marker")))

    def test_a_background_job_is_not_asked(self):
        self.expiring()
        self.accounts(self.ask())
        wrapper = (
            "import json, subprocess, sys\n"
            "p = subprocess.Popen(json.loads(sys.argv[1]), process_group=0)\n"
            "try:\n"
            "    sys.exit(p.wait(timeout=15))\n"
            "except subprocess.TimeoutExpired:\n"
            "    p.kill()\n"
            "    print('STOPPED')\n"
            "    sys.exit(9)\n"
        )
        argv = [sys.executable, "-c", wrapper, json.dumps(self.argv(["stub:one"]))]
        out, code = self.converse(argv, [b"y\n"], session=True)
        self.assertEqual(code, 0, out)
        self.assertNotIn("STOPPED", out)
        self.assertNotIn(PROMPT, out)
        self.assertFalse(os.path.exists(self.path("stub.marker")))

    def test_the_foreground_job_of_a_controlling_terminal_is_asked(self):
        self.expiring()
        self.accounts(self.ask())
        out, code = self.converse(self.argv(["stub:one"]), [b"n\n"], session=True)
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count(PROMPT), 1)

    def test_only_a_typed_expiry_is_asked_about(self):
        self.provider(
            "stub", "def fetch(a):\n    raise RuntimeError('claude login expired; run: ai-usage login stub:one')\n"
        )
        self.accounts(self.ask())
        out, code = self.converse(self.argv(["stub:one"]), [])
        self.assertEqual(code, 0)
        self.assertNotIn(PROMPT, out)

    def test_anything_but_yes_reads_nothing_again(self):
        for label, reply in (("n", b"n\n"), ("blank", b"\n"), ("eof", b"\x04")):
            with self.subTest(label):
                self.expiring()
                self.accounts(self.ask())
                out, code = self.converse(self.argv(["stub:one"]), [reply])
                self.assertEqual(code, 0)
                self.assertFalse(os.path.exists(self.path("stub.marker")))
                self.assertEqual(block_lines(out).count("stub:one"), 1)

    def test_a_failed_hook_reads_nothing_again(self):
        self.expiring()
        for label, login in (
            ("exit 3", self.hook("echo HOOK-RAN\nexit 3")),
            ("missing", '["/nonexistent/hook"]'),
        ):
            with self.subTest(label):
                self.accounts({"stub:one": {"login": login, "login_auto": '"ask"'}})
                out, code = self.converse(self.argv(["stub:one"]), [b"y\n"])
                self.assertEqual(code, 0)
                self.assertEqual(block_lines(out).count("stub:one"), 1)
                if label == "missing":
                    self.assertIn("ai-usage: cannot start the login hook for stub:one", out)

    def test_a_still_expired_account_is_shown_and_not_asked_again(self):
        self.expiring()
        self.accounts({"stub:one": {"login": self.hook("echo HOOK-RAN"), "login_auto": '"ask"'}})
        out, code = self.converse(self.argv(["stub:one"]), [b"y\n"])
        self.assertEqual(code, 0)
        self.assertEqual(out.count(PROMPT), 1)
        self.assertEqual(block_lines(out).count("stub:one"), 2)
        self.assertEqual(out.count("\u2717 claude login expired; run: ai-usage login stub:one"), 2)

    def test_one_account_at_a_time(self):
        self.expiring("stub")
        self.expiring("other")
        self.accounts({**self.ask("stub"), **self.ask("other")})
        out, code = self.converse(self.argv(["stub:one", "other:one"]), [b"y\n", b"\x04"])
        self.assertEqual(code, 0)
        first = out.index("HOOK-RAN")
        block = out.index("stub:one\n  m", first)
        second_prompt = out.index("Log in to other:one now?")
        self.assertLess(block, second_prompt)
        self.assertEqual(out.count("HOOK-RAN"), 1)

    def test_end_of_input_ends_all_questions_and_a_blank_line_skips_one(self):
        self.expiring("stub")
        self.expiring("other")
        self.accounts({**self.ask("stub"), **self.ask("other")})
        out, code = self.converse(self.argv(["stub:one", "other:one"]), [b"\x04"])
        self.assertEqual(code, 0)
        self.assertEqual(out.count(PROMPT), 1)
        out, code = self.converse(self.argv(["stub:one", "other:one"]), [b"\n", b"n\n"])
        self.assertEqual(code, 0)
        self.assertEqual(out.count(PROMPT), 2)
        self.assertEqual(out.count("HOOK-RAN"), 0)

    def test_a_repeated_spec_is_asked_once(self):
        self.expiring()
        self.accounts(self.ask())
        out, code = self.converse(self.argv(["stub:one", "stub:one"]), [b"n\n"])
        self.assertEqual(code, 0)
        self.assertEqual(out.count(PROMPT), 1)

    def test_the_exit_status_is_the_same_for_yes_and_no(self):
        codes = []
        for reply in (b"y\n", b"n\n"):
            for name in ("stub.marker",):
                if os.path.exists(self.path(name)):
                    os.remove(self.path(name))
            self.expiring()
            self.accounts(self.ask())
            codes.append(self.converse(self.argv(["stub:one"]), [reply])[1])
        self.assertEqual(codes, [0, 0])

    def test_no_prompt_and_one_run_when_nothing_is_expired(self):
        self.provider("stub", "open(%r, 'a').write('x\\n')\ndef fetch(a):\n    return [%r]\n" % (self.path("stub.calls"), METER))
        self.accounts(self.ask())
        out, code = self.converse(self.argv(["stub:one"]), [])
        self.assertEqual(code, 0)
        self.assertNotIn(PROMPT, out)
        self.assertEqual(self.calls(), 1)

    def test_a_hook_that_rewrites_the_accounts_file_cannot_run_another_hook(self):
        self.expiring()
        other = self.path("other.marker")
        replacement = '[accounts."stub:one"]\\nlogin = [\\"/usr/bin/touch\\", \\"%s\\"]\\n' % other
        hook = self.hook("touch %s\nprintf '%s' > %s" % (self.path("stub.marker"), replacement, self.accounts_path))
        self.accounts({"stub:one": {"login": hook, "login_auto": '"ask"'}})
        out, code = self.converse(self.argv(["stub:one"]), [b"y\n"])
        self.assertEqual(code, 0, out)
        self.assertFalse(os.path.exists(other))
        self.assertIn("stub:one\n  m", out)

    def test_leading_dash_paths_reach_the_fresh_process(self):
        self.expiring()
        self.accounts(self.ask())
        os.rename(self.accounts_path, self.path("-fixture.toml"))
        os.rename(self.providers, self.path("-providers"))
        argv = self.argv(["stub:one"], accounts="--accounts=-fixture.toml", providers="--providers=-providers")
        out, code = self.converse(argv, [b"y\n"], cwd=self.dir)
        self.assertEqual(code, 0, out)
        self.assertIn("HOOK-RAN\n", out)
        self.assertEqual(self.calls(), 2)
        self.assertIn("stub:one\n  m", out[out.index("HOOK-RAN"):])

    def test_a_huge_timeout_is_supported(self):
        self.expiring()
        self.accounts(self.ask())
        argv = self.argv(["stub:one"], extra=("--timeout=1e100",))
        out, code = self.converse(argv, [b"y\n"])
        self.assertEqual(code, 0, out)
        self.assertIn("stub:one\n  m", out[out.index("HOOK-RAN"):])

    def test_a_missing_provider_is_a_normal_row_in_the_second_block(self):
        self.expiring()
        gone_hook = self.hook("rm %s\ntouch %s" % (os.path.join(self.providers, "stub.py"), self.path("stub.marker")))
        self.accounts({"stub:one": {"login": gone_hook, "login_auto": '"ask"'}})
        out, code = self.converse(self.argv(["stub:one"]), [b"y\n"])
        self.assertEqual(code, 0)
        self.assertIn("\u2717 unknown provider: stub", out)

    def test_the_provider_still_runs_with_the_installed_style_import_path(self):
        helpers = self.path("helpers")
        os.mkdir(helpers)
        with open(os.path.join(helpers, "helper_mod.py"), "w") as handle:
            handle.write("METER = %r\n" % METER)
        marker = self.path("stub.marker")
        self.provider(
            "stub",
            "import os\nfrom ai_usage import LoginExpired\n"
            "def fetch(a):\n"
            "    if not os.path.exists(%r):\n"
            "        raise LoginExpired('claude login expired')\n"
            "    import helper_mod\n"
            "    return [helper_mod.METER]\n" % marker,
        )
        self.accounts(self.ask())
        env = dict(os.environ, PYTHONPATH=helpers)
        for flags, works in ((), True), (("-E",), False), (("-I",), False):
            with self.subTest(flags=flags):
                if os.path.exists(marker):
                    os.remove(marker)
                out, code = self.converse(self.argv(["stub:one"], flags=flags), [b"y\n"], env=env)
                self.assertEqual(code, 0, out)
                self.assertIn("HOOK-RAN", out)
                tail = out[out.index("HOOK-RAN"):]
                if works:
                    self.assertIn("stub:one\n  m", tail)
                else:
                    self.assertIn("No module named 'helper_mod'", tail)

    def test_python_options_and_limits_reach_the_fresh_process(self):
        marker = self.path("stub.marker")
        big = "9" * 5001
        self.provider(
            "stub",
            "import os, sys\nfrom ai_usage import LoginExpired\n"
            "def fetch(a):\n"
            "    if not os.path.exists(%r):\n"
            "        raise LoginExpired('claude login expired')\n"
            "    open(%r, 'w').write(str(sys.flags.utf8_mode))\n"
            "    return [{'name': 'm', 'used': int(%r), 'limit': None, 'unit': 'tokens', 'resets_at': None}]\n"
            % (marker, self.path("utf8"), big),
        )
        self.accounts(self.ask())
        argv = self.argv(["stub:one"], flags=("-X", "int_max_str_digits=0", "-X", "utf8"))
        out, code = self.converse(argv, [b"y\n"])
        self.assertEqual(code, 0, out)
        tail = out[out.index("HOOK-RAN"):]
        self.assertNotIn("\u2717", tail)
        self.assertIn("m", tail)
        with open(self.path("utf8")) as handle:
            self.assertEqual(handle.read(), "1")

    def test_the_interpreter_flag_helper_exists(self):
        self.assertIsInstance(subprocess._args_from_interpreter_flags(), list)


class Redaction(AskBase):
    def setUp(self):
        super().setUp()
        make_stub(
            self.dir,
            "security",
            "n=$(cat %s 2>/dev/null || echo 0)\nn=$((n+1))\necho $n > %s\n"
            'if [ "$n" = 1 ]; then echo %s; else echo other; fi' % (self.path("count"), self.path("count"), FAKE),
        )

    def provider_after_hook(self, tail):
        self.provider(
            "stub",
            "import os\nfrom ai_usage import LoginExpired\n"
            "def fetch(a):\n"
            "    if not os.path.exists(%r):\n"
            "        raise LoginExpired('claude login expired')\n" % self.path("stub.marker") + tail,
        )

    def test_a_password_only_the_first_report_read_is_removed_from_the_second_block(self):
        self.provider_after_hook("    raise RuntimeError('leak %s here')\n" % FAKE)
        self.accounts(self.ask(secret='"item-a"'))
        out, code = self.converse(self.argv(["stub:one"]), [b"y\n"])
        self.assertEqual(code, 0, out)
        self.assertIn("leak *** here", out)
        self.assertNotIn(FAKE, out)

    def test_a_meter_name_holding_the_password_is_withheld(self):
        self.provider_after_hook(
            "    return [{'name': 'x\\t%s', 'used': 1, 'limit': None, 'unit': 'tokens', 'resets_at': None}]\n" % FAKE
        )
        self.accounts(self.ask(secret='"item-a"'))
        out, code = self.converse(self.argv(["stub:one"]), [b"y\n"])
        self.assertEqual(code, 0, out)
        self.assertIn("provider output contained a secret", out)
        self.assertNotIn(FAKE, out)

    def test_the_first_reports_passwords_are_not_sent_to_the_fresh_process(self):
        self.provider_after_hook("    open(%r, 'w').write(repr(sorted(os.environ)))\n    return [%r]\n" % (self.path("env"), METER))
        self.accounts(self.ask(secret='"item-a"'))
        out, code = self.converse(self.argv(["stub:one"]), [b"y\n"])
        self.assertEqual(code, 0, out)
        with open(self.path("env")) as handle:
            self.assertNotIn(FAKE, handle.read())

    def test_a_credential_read_by_an_earlier_refresh_is_removed_from_a_later_one(self):
        first_marker = self.path("stub.marker")
        second_marker = self.path("other.marker")
        make_stub(
            self.dir,
            "security",
            'case "$5" in\n  item-a) echo "first-run-%s";;\n  item-b) if [ -e %s ]; then echo "third-%s"; else echo other; fi;;\nesac'
            % (FAKE, first_marker, FAKE),
        )
        self.provider(
            "stub",
            "import os\nfrom ai_usage import LoginExpired\n"
            "def fetch(a):\n"
            "    if not os.path.exists(%r):\n"
            "        raise LoginExpired('claude login expired')\n"
            "    return [%r]\n" % (first_marker, METER),
        )
        self.provider(
            "other",
            "import os\nfrom ai_usage import LoginExpired\n"
            "def fetch(a):\n"
            "    if not os.path.exists(%r):\n"
            "        raise LoginExpired('claude login expired')\n"
            "    raise RuntimeError('seen third-%s here')\n" % (second_marker, FAKE),
        )
        self.accounts({**self.ask("stub", secret='"item-a"'), **self.ask("other", secret='"item-b"')})
        out, code = self.converse(self.argv(["stub:one", "other:one"]), [b"y\n", b"y\n"])
        self.assertEqual(code, 0, out)
        self.assertNotIn("third-" + FAKE, out)


class Fixture(AskBase):
    def setUp(self):
        super().setUp()
        self.out = os.open(self.path("out"), os.O_RDWR | os.O_CREAT)
        self.addCleanup(os.close, self.out)

    def text(self):
        with open(self.path("out"), "rb") as handle:
            return handle.read().decode(errors="replace")

    def offer(self, specs=("stub:one",), mode="file", reply=None, timeout=1, grace=0.3, answers=None, patches=()):
        if reply is not None:
            with open(self.path("reply"), "wb") as handle:
                handle.write(reply)
        accounts = {spec: {"login": ["/usr/bin/true"]} for spec in specs}
        info = {"asks": list(specs), "secrets": [FAKE + "\nSECOND"]}
        env = {"REPLY_MODE": mode, "REPLY_FILE": self.path("reply"), "REPLY_DIR": self.dir}
        replies = answers if answers is not None else "y\n" * len(specs)
        stack = [
            mock.patch.dict(os.environ, env),
            mock.patch.object(sys, "stdin", io.StringIO(replies)),
            mock.patch.object(ai_usage, "REFRESH_GRACE", grace),
            *patches,
        ]
        for patcher in stack:
            patcher.start()
        try:
            start = time.monotonic()
            ai_usage.offer_logins(info, accounts, self.out, [sys.executable, REPLY], False, timeout)
            self.elapsed = time.monotonic() - start
        finally:
            for patcher in reversed(stack):
                patcher.stop()
        return info

    def fds(self):
        return sorted(os.listdir("/dev/fd"))

    def test_a_valid_answer_is_rendered(self):
        info = self.offer(reply=answer())
        self.assertIn("stub:one\n  m", self.text())
        self.assertEqual(info["secrets"], [FAKE + "\nSECOND"])

    def test_the_hint_is_built_by_the_parent(self):
        entry = {"spec": "stub:one", "ok": False, "error": "claude login expired"}
        self.offer(reply=answer(entry=entry, hinted=True))
        self.assertIn("claude login expired; run: ai-usage login stub:one", self.text())

    def test_a_multiline_credential_is_removed_before_the_cut(self):
        entry = {"spec": "stub:one", "ok": False, "error": "x " + FAKE + "\nSECOND tail"}
        self.offer(reply=answer(entry=entry))
        text = self.text()
        self.assertIn("x ***", text)
        self.assertNotIn(FAKE, text)
        self.assertNotIn("SECOND", text)

    def test_the_childs_secrets_are_kept_for_later_refreshes(self):
        info = self.offer(reply=answer(secrets=["child-secret"]))
        self.assertIn("child-secret", info["secrets"])

    def test_bad_answers_print_only_the_fixed_line(self):
        sentinel = "SENTINEL-" + FAKE
        meter_list = {"spec": "stub:one", "ok": True, "meters": [3]}
        cases = {
            "empty": b"",
            "not json": b"not json",
            "list": b"[]",
            "empty entry": b'{"entry": {}, "hinted": false, "secrets": []}',
            "hinted string": answer(hinted="yes"),
            "extra suffix key": answer(suffix=sentinel),
            "other spec": answer(spec="stub:two"),
            "ok string": answer(entry={"spec": "stub:one", "ok": "yes", "meters": []}),
            "error number": answer(entry={"spec": "stub:one", "ok": False, "error": 5}),
            "meters number": answer(entry=meter_list),
            "secrets number": answer(secrets=[5]),
            "deep": b"[" * 100000,
            "huge": b"x" * (1 << 20 + 1),
        }
        for label, reply in cases.items():
            with self.subTest(label):
                os.ftruncate(self.out, 0)
                os.lseek(self.out, 0, os.SEEK_SET)
                self.offer(reply=reply)
                text = self.text().replace("Log in to stub:one now? [y/N] ", "")
                self.assertEqual(text.strip(), "ai-usage: cannot read stub:one again")
                self.assertNotIn(sentinel, text)

    def test_a_child_that_stalls_before_replying_ends_at_the_deadline(self):
        before = self.fds()
        self.offer(mode="sleep", reply=answer())
        self.assertLess(self.elapsed, 2.8)
        self.assertIn("ai-usage: cannot read stub:one again", self.text())
        with open(self.path("pid")) as handle:
            self.assertTrue(gone(int(handle.read())))
        self.assertEqual(self.fds(), before)

    def test_a_writer_that_keeps_the_pipe_open_ends_at_the_deadline(self):
        self.offer(mode="linger", reply=answer())
        self.assertLess(self.elapsed, 2.8)
        self.assertIn("ai-usage: cannot read stub:one again", self.text())
        with open(self.path("pid2")) as handle:
            sleeper = int(handle.read())
        self.addCleanup(lambda: gone(sleeper, 0) or os.kill(sleeper, 9))

    def test_a_slow_exit_after_the_reply_keeps_its_own_status(self):
        self.offer(mode="slow0", reply=answer(), grace=5)
        self.assertIn("stub:one\n  m", self.text())
        self.assertTrue(os.path.exists(self.path("finished")))

    def test_a_non_zero_exit_after_the_reply_is_the_fixed_line(self):
        self.offer(mode="exit3", reply=answer())
        self.assertIn("ai-usage: cannot read stub:one again", self.text())
        self.assertNotIn("stub:one\n  m", self.text())

    def test_a_child_that_outlives_the_deadline_after_the_reply_is_reaped_and_the_next_spec_asked(self):
        self.offer(specs=("stub:one", "stub:two"), mode="stay", reply=answer(), grace=0.3)
        text = self.text()
        self.assertEqual(text.count("ai-usage: cannot read"), 2)
        with open(self.path("pid")) as handle:
            self.assertTrue(gone(int(handle.read())))

    def test_an_empty_non_zero_child_is_the_fixed_line(self):
        self.offer(mode="exit2", reply=b"")
        self.assertIn("ai-usage: cannot read stub:one again", self.text())

    def test_a_failed_launch_closes_both_ends_and_the_hook_still_ran(self):
        real = subprocess.Popen
        marker = self.path("hook-ran")

        def picky(*args, **kwargs):
            if "pass_fds" in kwargs:
                raise OSError("no")
            return real(*args, **kwargs)

        before = self.fds()
        accounts = {"stub:one": {"login": ["/usr/bin/touch", marker]}}
        info = {"asks": ["stub:one"], "secrets": []}
        with mock.patch.object(sys, "stdin", io.StringIO("y\n")), mock.patch.object(subprocess, "Popen", picky):
            ai_usage.offer_logins(info, accounts, self.out, [sys.executable, REPLY], False, 1)
        self.assertTrue(os.path.exists(marker))
        self.assertIn("ai-usage: cannot read stub:one again", self.text())
        self.assertEqual(self.fds(), before)

    def test_a_failing_prompt_read_is_reported_and_the_next_spec_asked(self):
        class Flaky:
            calls = 0

            def readline(self):
                Flaky.calls += 1
                if Flaky.calls == 1:
                    raise OSError("tty gone")
                return "n\n"

        accounts = {"stub:one": {"login": ["/usr/bin/true"]}, "stub:two": {"login": ["/usr/bin/true"]}}
        info = {"asks": ["stub:one", "stub:two"], "secrets": []}
        with mock.patch.object(sys, "stdin", Flaky()):
            ai_usage.offer_logins(info, accounts, self.out, [sys.executable, REPLY], False, 1)
        self.assertIn("ai-usage: cannot ask about stub:one", self.text())
        self.assertIn("Log in to stub:two now?", self.text())

    def test_a_failing_write_of_the_block_is_caught(self):
        real = ai_usage.write_all

        def picky(descriptor, data):
            if b"stub:one\n  m" in bytes(data):
                raise OSError("full")
            return real(descriptor, data)

        with mock.patch.object(ai_usage, "write_all", picky):
            self.offer(specs=("stub:one", "stub:two"), reply=answer("stub:one"))
        text = self.text()
        self.assertIn("ai-usage: cannot read stub:one again", text)
        self.assertIn("Log in to stub:two now?", text)

    def test_large_descriptor_numbers_work(self):
        self.write("reply", answer().decode())
        run = self.fresh(
            textwrap.dedent("""
            import io, os, resource, sys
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
            os.environ.update(REPLY_MODE="file", REPLY_FILE=%r, REPLY_DIR=%r)
            out = os.open(%r, os.O_RDWR | os.O_CREAT)
            sys.stdin = io.StringIO("y\\n")
            ai_usage.offer_logins({"asks": ["stub:one"], "secrets": []}, {"stub:one": {"login": ["/usr/bin/true"]}},
                                  out, [sys.executable, %r], False, 5)
            os.lseek(out, 0, 0)
            print("stub:one\\n  m" in os.read(out, 100000).decode())
            """)
            % (self.path("reply"), self.dir, self.path("big-out"), REPLY)
        )
        self.assertEqual(run.stdout.strip(), "True", run.stderr)


class DirectInvocation(AskBase):
    def setUp(self):
        super().setUp()
        make_stub(self.dir, "security", "echo %s" % FAKE)
        self.marker = self.path("ran")
        self.provider("stub", "open(%r, 'w').close()\ndef fetch(a):\n    raise RuntimeError('bad ' + a['secret'])\n" % self.marker)
        self.accounts({"stub:one": {"secret": '"item-a"'}})
        self.files = {}

    def run_with(self, fetch_fd, specs=("stub:one",), stdout=None, stderr=None, pass_fds=(), shell=None):
        argv = [
            sys.executable,
            "-I",
            SCRIPT,
            "--accounts=" + self.accounts_path,
            "--providers=" + self.providers,
            "--fetch-fd=" + str(fetch_fd),
            *specs,
        ]
        out = stdout if stdout is not None else open(self.path("stdout"), "wb")
        err = stderr if stderr is not None else open(self.path("stderr"), "wb")
        run = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err, pass_fds=pass_fds, timeout=60)
        return run.returncode

    def streams(self):
        text = ""
        for name in ("stdout", "stderr"):
            if os.path.exists(self.path(name)):
                with open(self.path(name), "rb") as handle:
                    text += handle.read().decode(errors="replace")
        return text

    def assert_refused(self, code, extra=""):
        self.assertEqual(code, 2)
        self.assertFalse(os.path.exists(self.marker))
        text = self.streams() + extra
        self.assertNotIn(FAKE, text)
        self.assertIn("--fetch-fd needs", self.streams())

    def test_standard_and_unopened_descriptors_are_refused(self):
        for number in (1, 2, 7):
            with self.subTest(number):
                self.assert_refused(self.run_with(number))

    def test_a_file_a_terminal_and_a_read_end_are_refused(self):
        regular = os.open(self.path("target"), os.O_RDWR | os.O_CREAT)
        master, slave = pty.openpty()
        r, w = os.pipe()
        for label, fd in (("file", regular), ("terminal", slave), ("read end", r)):
            with self.subTest(label):
                self.assert_refused(self.run_with(fd, pass_fds=(fd,)))
        for fd in (regular, master, slave, r, w):
            os.close(fd)
        with open(self.path("target"), "rb") as handle:
            self.assertEqual(handle.read(), b"")

    def test_an_alias_of_a_piped_standard_stream_is_refused(self):
        for label in ("stdout", "stderr"):
            with self.subTest(label):
                r, w = os.pipe()
                alias = {"stdout": None, "stderr": None}
                alias[label] = w
                code = self.run_with(w, pass_fds=(w,), **alias)
                os.write(w, b"a")
                self.assertEqual(os.read(r, 1), b"a")
                os.close(w)
                data = os.read(r, 100000)
                os.close(r)
                self.assertEqual(code, 2)
                self.assertFalse(os.path.exists(self.marker))
                self.assertNotIn(FAKE.encode(), data)

    def test_a_good_pipe_needs_exactly_one_valid_spec(self):
        for specs in ((), ("stub:one", "stub:two"), ("login",), ("login", "stub:one")):
            with self.subTest(specs):
                r, w = os.pipe()
                code = self.run_with(w, specs=specs, pass_fds=(w,))
                os.close(w)
                data = os.read(r, 100000)
                os.close(r)
                self.assertEqual(data, b"")
                self.assert_refused(code)

    def test_an_out_of_range_descriptor_is_refused_with_the_message(self):
        for number in ("99999999999999999999", "2147483648", "-1"):
            with self.subTest(number):
                self.assert_refused(self.run_with(number))

    def test_a_non_integer_is_an_argparse_error(self):
        code = self.run_with("abc")
        self.assertEqual(code, 2)
        self.assertIn("invalid int value", self.streams())
        self.assertFalse(os.path.exists(self.marker))

    def test_a_write_only_pipe_gets_the_answer_and_the_streams_stay_empty(self):
        r, w = os.pipe()
        code = self.run_with(w, pass_fds=(w,))
        os.close(w)
        data = b""
        while True:
            chunk = os.read(r, 65536)
            if not chunk:
                break
            data += chunk
        os.close(r)
        self.assertEqual(code, 0)
        self.assertEqual(self.streams(), "")
        reply = json.loads(data)
        self.assertEqual(sorted(reply), ["entry", "hinted", "secrets"])
        self.assertEqual(reply["entry"]["spec"], "stub:one")
        self.assertEqual(reply["entry"]["error"], "bad " + FAKE)
        self.assertIn(FAKE, reply["secrets"])
        self.assertTrue(os.path.exists(self.marker))


if __name__ == "__main__":
    unittest.main()
