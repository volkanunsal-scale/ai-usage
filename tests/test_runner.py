import datetime
import json
import os
import re
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

import ai_usage
from test_ai_usage import FAKE, HERE, Base, gone, make_stub

SCRIPT = os.path.join(HERE, "ai_usage.py")
GOOD = "def fetch(account):\n    return [{'name': 'm', 'used': 1, 'limit': 4, 'unit': 'tokens', 'resets_at': None}]\n"
METER = {"name": "m", "used": 1, "limit": 4, "unit": "tokens", "resets_at": None, "left_percent": 75}
ENTRY = {"ok": True, "meters": [METER]}


def meter(**changes):
    base = {"name": "m", "used": 1, "limit": 4, "unit": "tokens", "resets_at": None}
    base.update(changes)
    return base


class StepClock:
    def __init__(self, values, delay_from=None):
        self.values = list(values)
        self.last = self.values[0]
        self.main = threading.main_thread()
        self.delay_from = delay_from

    def __call__(self):
        if threading.current_thread() is self.main and self.values:
            value = self.values.pop(0)
            if self.delay_from is not None and value >= self.delay_from:
                time.sleep(0.4)
            self.last = value
        return self.last


TEXT_NOW = datetime.datetime(2026, 12, 19, 5, 0, tzinfo=datetime.timezone.utc)
ANSI = re.compile(r"\x1b\[[0-9;]*m")


TEXT_ENTRIES = [
    {
        "spec": "claude:work",
        "ok": True,
        "meters": [
            {"name": "extra usage", "used": 3780.72, "limit": 4000.0, "unit": "usd", "resets_at": None, "left_percent": 5},
            {
                "name": "weekly",
                "used": 82.0,
                "limit": 100,
                "unit": "percent",
                "resets_at": "2026-12-21T07:00:00+00:00",
                "left_percent": 18,
            },
        ],
    },
    {
        "spec": "litellm:default",
        "ok": True,
        "meters": [{"name": "spend", "used": 5.21, "limit": None, "unit": "usd", "resets_at": None, "left_percent": None}],
    },
    {"spec": "agy:default", "ok": False, "error": "Error: no quota summary is available for this account"},
    {"spec": "x:y", "ok": True, "meters": []},
]

def gauge(filled):
    return "\u2588" * filled + "\u2591" * (20 - filled)


TEXT_BLOCKS = "\n".join(
    [
        "claude:work",
        "  extra usage  " + gauge(1) + " " + "  5% left" + "  " + "$3,780.72 of $4,000.00",
        "  weekly       " + gauge(4) + " " + " 18% left" + "  " + "82% used".ljust(22) + "  resets in 2d 2h",
        "",
        "litellm:default",
        "  spend        " + "no limit".ljust(30) + "  " + "$5.21",
        "",
        "agy:default",
        "  \u2717 Error: no quota summary is available for this account",
        "",
        "x:y",
        "  \u2013 no meters",
    ]
)


class Format(unittest.TestCase):
    def test_json_is_indented_two_spaces_and_round_trips(self):
        text = ai_usage.render(TEXT_ENTRIES, "json")
        self.assertEqual(text, json.dumps({"results": TEXT_ENTRIES}, indent=2) + "\n")
        self.assertTrue(text.startswith('{\n  "results": [\n    {\n      "spec": "claude:work",'))
        self.assertEqual(json.loads(text), {"results": TEXT_ENTRIES})

    def text(self, entries=None, **kwargs):
        return ai_usage.render(TEXT_ENTRIES if entries is None else entries, "text", now=TEXT_NOW, **kwargs)

    def test_text_is_one_block_per_account(self):
        self.assertEqual(self.text(), TEXT_BLOCKS + "\n")

    def test_text_lines_have_no_trailing_spaces(self):
        for color in (False, True):
            for line in self.text(color=color).splitlines():
                self.assertEqual(line, line.rstrip())

    def test_text_without_color_has_no_escape_codes(self):
        self.assertNotIn("\x1b", self.text())

    def test_text_with_color_is_the_same_text_plus_codes(self):
        colored = self.text(color=True)
        self.assertIn("\x1b[", colored)
        self.assertEqual(ANSI.sub("", colored), self.text())

    def test_bar_color_follows_what_is_left(self):
        def bar_codes(left):
            entry = [{"spec": "a:b", "ok": True, "meters": [
                {"name": "n", "used": 100 - left, "limit": 100, "unit": "tokens", "resets_at": None, "left_percent": left}]}]
            line = self.text(entry, color=True).splitlines()[1]
            return re.findall(r"\x1b\[(\d+)m[\u2588\u2591]", line)

        for left, code in ((100, "32"), (50, "32"), (49, "33"), (20, "33"), (19, "31"), (0, "31")):
            with self.subTest(left=left):
                self.assertIn(code, bar_codes(left))

    def test_bar_fill_rounds_to_twentieths(self):
        for left, filled in ((0, 0), (2, 0), (3, 1), (5, 1), (18, 4), (50, 10), (97, 19), (98, 20), (100, 20)):
            entry = [{"spec": "a:b", "ok": True, "meters": [
                {"name": "n", "used": 0, "limit": 100, "unit": "tokens", "resets_at": None, "left_percent": left}]}]
            with self.subTest(left=left):
                self.assertIn(gauge(filled) + " ", self.text(entry))

    def test_resets_label(self):
        cases = [
            ("2026-12-21T07:00:00+00:00", "resets in 2d 2h"),
            ("2026-12-19T06:40:00+00:00", "resets in 1h 40m"),
            ("2026-12-19T05:00:30+00:00", "resets in 1m"),
            ("2026-12-19T05:42:00+00:00", "resets in 42m"),
            ("2026-12-19T05:00:00+00:00", "resets now"),
            ("2026-12-01T00:00:00+00:00", "resets now"),
            ("2026-12-21T07:00:00", "resets in 2d 2h"),
            ("2026-12-21T02:00:00-05:00", "resets in 2d 2h"),
            ("2027-01-01T00:00:00Z", "resets in 12d 19h"),
            ("soon", "resets soon"),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(ai_usage.resets_label(value, TEXT_NOW), expected)

    def test_text_amounts_by_unit(self):
        cases = [
            ("percent", 62, "62%"),
            ("percent", 62.5, "62.5%"),
            ("usd", 12, "$12.00"),
            ("usd", 1294.1666, "$1,294.17"),
            ("tokens", 1500000, "1,500,000"),
            ("tokens", 1500000.0, "1,500,000"),
            ("tokens", 0.5, "0.50"),
            ("usd", 10**400, "$" + format(10**400, ",") + ".00"),
        ]
        for unit, value, expected in cases:
            with self.subTest(unit=unit, value=value):
                self.assertEqual(ai_usage.amount(value, unit), expected)

    def test_text_replaces_unprintable_characters(self):
        entries = [
            {"spec": "a:b", "ok": False, "error": "bad \x1b[31m red \x07 bell\nnext \u202e flip"},
            {
                "spec": "c:d",
                "ok": True,
                "meters": [{"name": "n\x1b]0;x\x07", "used": 1, "limit": None, "unit": "tokens", "resets_at": None, "left_percent": None}],
            },
        ]
        text = self.text(entries)
        for bad in ("\x1b", "\x07", "\u202e"):
            self.assertNotIn(bad, text)
        self.assertEqual(len(text.splitlines()), 5)
        self.assertIn("\u2717 bad ?[31m red ? bell?next ? flip", text)

    def test_unknown_format_is_refused(self):
        with self.assertRaises(ValueError):
            ai_usage.render(TEXT_ENTRIES, "xml")


class Pure(unittest.TestCase):
    def test_valid_spec(self):
        for good in ("claude:work", "agy:default", "a-b:c.d_e-f"):
            self.assertTrue(ai_usage.valid_spec(good), good)
        for bad in ("claude", "../x:y", "claude:", "claude:work\n", "Claude:work", ":x", "a:b c"):
            self.assertFalse(ai_usage.valid_spec(bad), repr(bad))

    def test_spec_check_is_linear(self):
        start = time.monotonic()
        self.assertFalse(ai_usage.valid_spec("a" * 131072 + ":" + "b" * 131072 + "!"))
        self.assertLess(time.monotonic() - start, 0.2)

    def test_default_providers_dir_through_symlink(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            link = os.path.join(tmp, "ai-usage")
            os.symlink(SCRIPT, link)
            self.assertEqual(
                ai_usage.default_providers_dir(link), os.path.join(os.path.realpath(HERE), "providers")
            )

    def test_find_provider(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            open(os.path.join(tmp, "x.py"), "w").close()
            os.mkdir(os.path.join(tmp, "d.py"))
            self.assertEqual(ai_usage.find_provider(tmp, "x"), os.path.join(tmp, "x.py"))
            self.assertIsNone(ai_usage.find_provider(tmp, "y"))
            self.assertIsNone(ai_usage.find_provider(tmp, "d"))

    def test_meter_has_six_fields(self):
        out = ai_usage.normalize_meters([meter()])
        self.assertEqual(list(out[0]), ["name", "used", "limit", "unit", "resets_at", "left_percent"])

    def test_left_percent(self):
        def left(used, limit, unit="tokens"):
            return ai_usage.normalize_meters([meter(used=used, limit=limit, unit=unit)])[0]["left_percent"]

        self.assertEqual(left(62, 100), 38)
        self.assertEqual(left(412, 5000), 92)
        self.assertEqual(left(150, 100), 0)
        self.assertEqual(left(0, 100), 100)
        self.assertEqual(left(-5, 100), 100)
        self.assertIsNone(left(5, None))
        self.assertIsNone(left(5, 0))

    def test_meter_number_extremes(self):
        def left(used, limit):
            return ai_usage.normalize_meters([meter(used=used, limit=limit)])[0]["left_percent"]

        self.assertEqual(left(1e308, 1e-308), 0)
        self.assertEqual(left(1.0, 10**400), 100)
        self.assertEqual(left(10**400, 10**400), 0)
        for bad in (float("inf"), float("nan")):
            with self.assertRaisesRegex(ValueError, "invalid meter from provider"):
                ai_usage.normalize_meters([meter(used=bad)])

    def test_invalid_meters_raise(self):
        cases = [
            {"name": "x"},
            meter(used=float("nan")),
            meter(unit="seconds"),
            meter(used=True),
            meter(limit=True),
            meter(unit="percent", limit=50),
            meter(resets_at=5),
            meter(resets_at="not a date"),
            meter(name=""),
            meter(limit=-1),
            meter(used=10**5000),
        ]
        for index, case in enumerate(cases):
            with self.subTest(case=index):
                with self.assertRaisesRegex(ValueError, "invalid meter from provider"):
                    ai_usage.normalize_meters([case])
        with self.assertRaises(ValueError):
            ai_usage.normalize_meters("not a list")

    def test_percent_meter_with_limit_100_is_valid(self):
        out = ai_usage.normalize_meters([meter(unit="percent", used=79, limit=100, resets_at="2026-12-21T07:00:00+00:00")])
        self.assertEqual(out[0]["left_percent"], 21)

    def test_accept_result_rejects_late_completion(self):
        entry = {"spec": "a:b", "ok": True}
        self.assertIsNone(ai_usage.accept_result((entry, 10.0), 9.9))
        self.assertEqual(ai_usage.accept_result((entry, 10.0), 10.0), entry)
        self.assertIsNone(ai_usage.accept_result(None, 10.0))


class Cli(Base):
    def setUp(self):
        super().setUp()
        self.providers = os.path.join(self.dir, "providers")
        os.mkdir(self.providers)
        self.accounts_path = os.path.join(self.dir, "accounts.toml")
        self.pidfile = os.path.join(self.dir, "pid")

    def provider(self, name, body):
        with open(os.path.join(self.providers, name + ".py"), "w") as handle:
            handle.write(body)

    def accounts(self, tables):
        lines = []
        for spec, table in tables.items():
            lines.append('[accounts."%s"]' % spec)
            for key, value in table.items():
                lines.append("%s = %s" % (key, value))
        self.write("accounts.toml", "\n".join(lines) + "\n")

    def security(self, items):
        import shlex

        cases = []
        for item, action in items.items():
            if action.startswith("exec ") or action.startswith("echo $$"):
                cases.append("  %s) %s;;" % (item, action))
            else:
                cases.append("  %s) printf '%%s\\n' %s;;" % (item, shlex.quote(action)))
        make_stub(self.dir, "security", 'case "$5" in\n%s\n  *) exit 44;;\nesac' % "\n".join(cases))

    def run_cli(self, specs, timeout="5", extra=(), accounts=True, plain=False):
        argv = [sys.executable, "-I", SCRIPT]
        if accounts:
            argv += ["--accounts", self.accounts_path]
        argv += ["--providers", self.providers, "--timeout=" + str(timeout)]
        if not plain:
            argv += ["--format", "json"]
        argv += [*extra, *specs]
        return subprocess.run(argv, capture_output=True, text=True, timeout=90)

    def results(self, run):
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)["results"]

    def test_command_prints_json(self):
        self.provider("stub", GOOD)
        self.accounts({"stub:one": {}})
        run = self.run_cli(["stub:one"])
        self.assertEqual(run.returncode, 0)
        self.assertEqual(
            run.stdout,
            "{\n"
            '  "results": [\n'
            "    {\n"
            '      "spec": "stub:one",\n'
            '      "ok": true,\n'
            '      "meters": [\n'
            "        {\n"
            '          "name": "m",\n'
            '          "used": 1,\n'
            '          "limit": 4,\n'
            '          "unit": "tokens",\n'
            '          "resets_at": null,\n'
            '          "left_percent": 75\n'
            "        }\n"
            "      ]\n"
            "    }\n"
            "  ]\n"
            "}\n",
        )

    def test_format_text_is_the_default(self):
        self.provider("stub", GOOD)
        self.accounts({"stub:one": {}})
        default = self.run_cli(["stub:one"], plain=True)
        explicit = self.run_cli(["stub:one"], extra=["--format", "text"])
        self.assertEqual(default.returncode, 0, default.stderr)
        self.assertEqual(default.stdout, explicit.stdout)
        self.assertTrue(default.stdout.startswith("stub:one\n"))
        self.assertNotIn("\x1b", default.stdout)

    def test_no_spec_reports_every_account_in_file_order(self):
        self.provider("stub", GOOD)
        self.provider("bad", "def fetch(a):\n    raise RuntimeError('nope')\n")
        self.accounts({"stub:one": {}, "bad:two": {}, "stub:three": {}})
        run = self.run_cli([])
        self.assertEqual([r["spec"] for r in self.results(run)], ["stub:one", "bad:two", "stub:three"])

    def test_no_spec_prints_a_table_by_default(self):
        self.provider("stub", GOOD)
        self.accounts({"stub:one": {}, "stub:two": {}})
        run = self.run_cli([], plain=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        row = "  m  " + gauge(15) + " " + " 75% left" + "  1 of 4\n"
        self.assertEqual(run.stdout, "stub:one\n" + row + "\nstub:two\n" + row)

    def test_no_spec_and_no_accounts_exits_2(self):
        for body in (None, "version = 1\n"):
            if body is not None:
                self.write("accounts.toml", body)
            run = self.run_cli([], plain=True)
            self.assertEqual(run.returncode, 2, body)
            self.assertEqual(run.stdout, "")
            self.assertIn("no accounts", run.stderr)

    def test_no_spec_refuses_an_account_key_that_is_not_a_spec(self):
        self.provider("stub", GOOD)
        self.accounts({"stub:one": {}, "../x:y": {}})
        run = self.run_cli([])
        self.assertEqual(run.returncode, 2)
        self.assertEqual(run.stdout, "")
        self.assertIn("not a provider:account spec", run.stderr)

    def test_format_text_prints_a_table(self):
        self.provider("stub", GOOD)
        self.provider("bad", "def fetch(a):\n    raise RuntimeError('nope')\n")
        self.accounts({"stub:one": {}, "bad:two": {}})
        run = self.run_cli(["stub:one", "bad:two"], extra=["--format=text"])
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(
            run.stdout,
            "stub:one\n"
            "  m  " + gauge(15) + " " + " 75% left" + "  1 of 4\n"
            "\n"
            "bad:two\n"
            "  \u2717 nope\n",
        )
        self.assertEqual(run.stderr, "")

    def test_color_always_adds_escape_codes_and_never_does_not(self):
        self.provider("stub", GOOD)
        self.accounts({"stub:one": {}})
        plain = self.run_cli(["stub:one"], plain=True)
        colored = self.run_cli(["stub:one"], plain=True, extra=["--color", "always"])
        never = self.run_cli(["stub:one"], plain=True, extra=["--color", "never"])
        self.assertIn("\x1b[", colored.stdout)
        self.assertEqual(ANSI.sub("", colored.stdout), plain.stdout)
        self.assertEqual(never.stdout, plain.stdout)

    def test_color_does_not_touch_json(self):
        self.provider("stub", GOOD)
        self.accounts({"stub:one": {}})
        with_color = self.run_cli(["stub:one"], extra=["--color", "always"])
        without = self.run_cli(["stub:one"])
        self.assertEqual(with_color.stdout, without.stdout)

    def test_unknown_color_is_a_usage_error(self):
        run = self.run_cli(["stub:one"], extra=["--color", "rainbow"])
        self.assertEqual(run.returncode, 2)
        self.assertEqual(run.stdout, "")
        self.assertIn("invalid choice", run.stderr)

    def test_unknown_format_is_a_usage_error(self):
        self.provider("stub", GOOD)
        self.accounts({"stub:one": {}})
        run = self.run_cli(["stub:one"], extra=["--format", "xml"])
        self.assertEqual(run.returncode, 2)
        self.assertEqual(run.stdout, "")
        self.assertIn("invalid choice", run.stderr)

    def test_entries_in_argument_order(self):
        self.provider("slow", "import time\ndef fetch(a):\n    time.sleep(0.3)\n    return [%r]\n" % meter())
        self.provider("fast", GOOD)
        self.accounts({"slow:a": {}, "fast:a": {}})
        out = self.results(self.run_cli(["slow:a", "fast:a"]))
        self.assertEqual([e["spec"] for e in out], ["slow:a", "fast:a"])
        for entry in out:
            self.assertEqual(sorted(entry), ["meters", "ok", "spec"])

    def test_fetch_receives_account_table(self):
        self.provider(
            "stub",
            "import json\ndef fetch(a):\n    return [{'name': json.dumps(a, sort_keys=True), 'used': 1, 'unit': 'tokens'}]\n",
        )
        self.accounts({"stub:one": {"region": '"eu"', "nested": "{a = 1}"}})
        out = self.results(self.run_cli(["stub:one"]))
        self.assertEqual(json.loads(out[0]["meters"][0]["name"]), {"nested": {"a": 1}, "region": "eu"})

    def test_account_table_values_pass_through_unchanged(self):
        self.provider(
            "stub",
            "def fetch(a):\n    return [{'name': type(a['expires']).__name__, 'used': 1, 'unit': 'tokens'}]\n",
        )
        self.accounts({"stub:one": {"expires": "2026-12-19T22:00:00Z"}})
        out = self.results(self.run_cli(["stub:one"]))
        self.assertEqual(out[0]["meters"][0]["name"], "datetime")

    def test_unknown_provider(self):
        self.accounts({})
        out = self.results(self.run_cli(["nosuch:a"]))
        self.assertEqual(out, [{"spec": "nosuch:a", "ok": False, "error": "unknown provider: nosuch"}])

    def test_unknown_account(self):
        self.provider("stub", GOOD)
        self.accounts({"stub:one": {}})
        out = self.results(self.run_cli(["stub:other"]))
        self.assertEqual(out, [{"spec": "stub:other", "ok": False, "error": "unknown account: stub:other"}])

    def test_unknown_provider_reported_before_unknown_account(self):
        out = self.results(self.run_cli(["nosuch:a"], accounts=False))
        self.assertEqual(out[0]["error"], "unknown provider: nosuch")

    def test_missing_accounts_file_means_unknown_account(self):
        self.provider("stub", GOOD)
        out = self.results(self.run_cli(["stub:one", "stub:two"]))
        self.assertEqual([e["error"] for e in out], ["unknown account: stub:one", "unknown account: stub:two"])

    def test_provider_error_is_isolated(self):
        self.provider("boom", "def fetch(a):\n    raise RuntimeError('line one\\nline two')\n")
        self.provider("fine", GOOD)
        self.accounts({"boom:a": {}, "fine:a": {}})
        out = self.results(self.run_cli(["boom:a", "fine:a"]))
        self.assertEqual(out[0], {"spec": "boom:a", "ok": False, "error": "line one"})
        self.assertEqual(out[1], {"spec": "fine:a", **ENTRY})

    def test_provider_exit_is_isolated(self):
        self.provider("quits", "import sys\ndef fetch(a):\n    sys.exit(3)\n")
        self.provider("missing", "import no_such_module_900\n")
        self.provider("nofetch", "x = 1\n")
        self.provider("fine", GOOD)
        self.accounts({"quits:a": {}, "missing:a": {}, "nofetch:a": {}, "fine:a": {}})
        out = self.results(self.run_cli(["quits:a", "missing:a", "nofetch:a", "fine:a"]))
        self.assertFalse(out[0]["ok"])
        self.assertFalse(out[1]["ok"])
        self.assertEqual(out[2]["error"], "provider has no fetch")
        self.assertEqual(out[3], {"spec": "fine:a", **ENTRY})

    def test_identical_specs_do_not_share_a_table(self):
        marker = os.path.join(self.dir, "called")
        self.provider(
            "stub",
            "import os\ndef fetch(a):\n    opts = a.pop('opts')\n    if not os.path.exists(%r):\n"
            "        open(%r, 'w').close()\n        raise RuntimeError('first')\n    return [%r]\n" % (marker, marker, meter()),
        )
        self.accounts({"stub:one": {"opts": "{x = 1}"}})
        out = self.results(self.run_cli(["stub:one", "stub:one"]))
        self.assertEqual(sorted(e["ok"] for e in out), [False, True])
        self.assertEqual(ai_usage.load_accounts(self.accounts_path), {"stub:one": {"opts": {"x": 1}}})

    def test_invalid_meter_from_provider(self):
        bodies = {
            "inv1": "[{'name': 'x'}]",
            "inv2": "[{'name': 'x', 'used': float('nan'), 'unit': 'tokens'}]",
            "inv3": "[{'name': 'x', 'used': 1, 'unit': 'seconds'}]",
            "inv4": "[{'name': 'x', 'used': True, 'unit': 'tokens'}]",
            "inv5": "[{'name': 'x', 'used': 1, 'limit': True, 'unit': 'tokens'}]",
            "inv6": "[{'name': 'x', 'used': 1, 'limit': 50, 'unit': 'percent'}]",
            "inv7": "[{'name': 'x', 'used': 1, 'unit': 'tokens', 'resets_at': 5}]",
        }
        for name, body in bodies.items():
            self.provider(name, "def fetch(a):\n    return %s\n" % body)
        self.provider("fine", GOOD)
        self.accounts({name + ":a": {} for name in list(bodies) + ["fine"]})
        run = self.run_cli([name + ":a" for name in list(bodies) + ["fine"]])
        self.assertNotIn("NaN", run.stdout)
        out = self.results(run)
        for entry in out[:-1]:
            self.assertEqual(entry["error"], "invalid meter from provider")
        self.assertEqual(out[-1], {"spec": "fine:a", **ENTRY})

    def test_unencodable_meter_is_isolated(self):
        self.provider(
            "big",
            "def fetch(a):\n    return [{'name': 'x', 'used': 10**5000, 'unit': 'tokens'}, %r]\n" % meter(),
        )
        self.provider("fine", GOOD)
        self.accounts({"big:a": {}, "fine:a": {}})
        out = self.results(self.run_cli(["big:a", "fine:a"]))
        self.assertEqual(out[0]["error"], "invalid meter from provider")
        self.assertEqual(out[1], {"spec": "fine:a", **ENTRY})

    def test_timeout_entry(self):
        self.provider("slow", "import time\ndef fetch(a):\n    time.sleep(5)\n")
        self.provider("fine", GOOD)
        self.accounts({"slow:a": {}, "fine:a": {}})
        start = time.monotonic()
        out = self.results(self.run_cli(["slow:a", "fine:a"], timeout="0.5"))
        self.assertLess(time.monotonic() - start, 3)
        self.assertEqual(out[0], {"spec": "slow:a", "ok": False, "error": "timeout"})
        self.assertEqual(out[1], {"spec": "fine:a", **ENTRY})

    def test_specs_run_concurrently(self):
        self.provider("nap", "import time\ndef fetch(a):\n    time.sleep(1)\n    return [%r]\n" % meter())
        self.accounts({"nap:a": {}, "nap:b": {}})
        start = time.monotonic()
        out = self.results(self.run_cli(["nap:a", "nap:b"]))
        self.assertLess(time.monotonic() - start, 1.8)
        self.assertTrue(all(e["ok"] for e in out))

    def test_huge_timeout_is_valid(self):
        self.provider("stub", GOOD)
        self.accounts({"stub:one": {}})
        out = self.results(self.run_cli(["stub:one"], timeout="1e100"))
        self.assertTrue(out[0]["ok"])

    def test_fractional_timeout_is_valid(self):
        self.provider("stub", GOOD)
        self.accounts({"stub:one": {}})
        self.assertTrue(self.results(self.run_cli(["stub:one"], timeout="0.5"))[0]["ok"])

    def test_bad_timeout_exits_2(self):
        for value in ("nan", "inf", "0", "-1"):
            run = self.run_cli(["stub:one"], timeout=value)
            self.assertEqual(run.returncode, 2, value)
            self.assertEqual(run.stdout, "")

    def test_malformed_spec_exits_2(self):
        for spec in ("claude", "../x:y", "claude:", "claude:work\n"):
            run = self.run_cli([spec])
            self.assertEqual(run.returncode, 2, repr(spec))
            self.assertIn("usage", run.stderr.lower())
            self.assertEqual(run.stdout, "")

    def test_bad_accounts_file_exits_2(self):
        cases = {
            "toml": b"accounts = = 1\n",
            "utf8": b"\xff\xfe",
            "list": b"accounts = []\n",
            "entry": b'[accounts]\n"a:b" = "item"\n',
            "secret": b'[accounts."a:b"]\nsecret = true\n',
        }
        for label, content in cases.items():
            with self.subTest(label):
                self.write("accounts.toml", content, mode="wb")
                run = self.run_cli(["a:b"])
                self.assertEqual(run.returncode, 2)
                self.assertIn("accounts file", run.stderr)
                self.assertEqual(run.stdout, "")
        if os.geteuid() != 0:
            os.chmod(self.accounts_path, 0)
            run = self.run_cli(["a:b"])
            self.assertEqual(run.returncode, 2)
            self.assertEqual(run.stdout, "")

    def test_bad_login_exits_2(self):
        self.provider("fine", GOOD)
        for label, value in (
            ("string", '"x"'),
            ("empty list", "[]"),
            ("empty item", '[""]'),
            ("number", '["a", 1]'),
            ("nul", '["true", "\\u0000"]'),
        ):
            with self.subTest(label):
                self.accounts({"fine:a": {"login": value}})
                run = self.run_cli(["fine:a"])
                self.assertEqual(run.returncode, 2)
                self.assertEqual(run.stdout, "")
                self.assertIn("login must be a non-empty list of non-empty strings", run.stderr)
                self.assertIn("accounts file", run.stderr)

    def test_bad_login_auto_exits_2(self):
        self.provider("fine", GOOD)
        for value in ('"no"', "1", "0", "1.0", "0.0"):
            with self.subTest(value):
                self.accounts({"fine:a": {"login_auto": value}})
                run = self.run_cli(["fine:a"])
                self.assertEqual(run.returncode, 2)
                self.assertEqual(run.stdout, "")
                self.assertIn('login_auto must be true, false or "ask"', run.stderr)

    def test_good_login_keys_load(self):
        self.provider("fine", GOOD)
        for value in ("false", "true", '"ask"'):
            with self.subTest(value):
                self.accounts({"fine:a": {"login": '["true"]', "login_auto": value}})
                self.assertTrue(self.results(self.run_cli(["fine:a"]))[0]["ok"])

    def test_hung_provider_does_not_hold_process(self):
        self.provider("hang", "import time\ndef fetch(a):\n    time.sleep(3600)\n")
        self.provider("fine", GOOD)
        self.accounts({"hang:a": {}, "fine:a": {}, "fine:b": {}})
        start = time.monotonic()
        out = self.results(self.run_cli(["hang:a", "fine:a", "fine:b"], timeout="2"))
        self.assertLess(time.monotonic() - start, 7)
        self.assertEqual(out[0]["error"], "timeout")
        self.assertTrue(out[1]["ok"])

    @unittest.skipUnless(os.environ.get("AI_USAGE_SLOW") == "1", "set AI_USAGE_SLOW=1")
    def test_hung_provider_with_default_timeout(self):
        self.provider("hang", "import time\ndef fetch(a):\n    time.sleep(3600)\n")
        self.accounts({"hang:a": {}})
        argv = [sys.executable, "-I", SCRIPT, "--accounts", self.accounts_path, "--providers", self.providers, "hang:a"]
        start = time.monotonic()
        run = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        self.assertLess(time.monotonic() - start, 25)
        self.assertEqual(json.loads(run.stdout)["results"][0]["error"], "timeout")

    def test_secret_resolved_and_redacted(self):
        self.security({"item-a": FAKE})
        self.provider("stub", "def fetch(a):\n    raise RuntimeError('bad ' + a['secret'])\n")
        self.accounts({"stub:one": {"secret": '"item-a"'}})
        run = self.run_cli(["stub:one"])
        self.assertEqual(self.results(run)[0]["error"], "bad ***")
        self.assertNotIn(FAKE, run.stdout + run.stderr)

    def test_provider_receives_the_password(self):
        self.security({"item-a": FAKE})
        self.provider("stub", "def fetch(a):\n    return [{'name': str(a['secret'] == %r), 'used': 1, 'unit': 'tokens'}]\n" % FAKE)
        self.accounts({"stub:one": {"secret": '"item-a"'}})
        self.assertEqual(self.results(self.run_cli(["stub:one"]))[0]["meters"][0]["name"], "True")

    def test_missing_keychain_item_entry(self):
        self.security({})
        self.provider("stub", GOOD)
        self.accounts({"stub:one": {"secret": '"item-a"'}})
        out = self.results(self.run_cli(["stub:one"]))
        self.assertEqual(out[0], {"spec": "stub:one", "ok": False, "error": "no keychain item: item-a"})

    def test_success_fields_never_carry_secret(self):
        for password in (FAKE, 'FAKE"SECRET\\900'):
            with self.subTest(password):
                self.security({"item-a": password})
                self.provider("stub", "def fetch(a):\n    return [{'name': a['secret'], 'used': 1, 'unit': 'tokens'}]\n")
                self.accounts({"stub:one": {"secret": '"item-a"'}})
                run = self.run_cli(["stub:one"])
                out = self.results(run)
                self.assertEqual(out[0], {"spec": "stub:one", "ok": False, "error": "provider output contained a secret"})
                self.assertNotIn(password, run.stdout)
                self.assertNotIn(json.dumps(password)[1:-1], run.stdout)

    def test_two_accounts_sharing_an_item_are_both_redacted(self):
        self.security({"item-a": FAKE})
        self.provider("stub", "def fetch(a):\n    raise RuntimeError('bad ' + a['secret'])\n")
        self.accounts({"stub:one": {"secret": '"item-a"'}, "stub:two": {"secret": '"item-a"'}})
        out = self.results(self.run_cli(["stub:one", "stub:two"]))
        self.assertEqual([e["error"] for e in out], ["bad ***", "bad ***"])

    def test_secret_from_one_spec_is_redacted_in_another(self):
        self.security({"item-a": FAKE})
        self.provider("withkey", GOOD)
        self.provider("echo", "def fetch(a):\n    raise RuntimeError('seen %s here')\n" % FAKE)
        self.provider("name", "def fetch(a):\n    return [{'name': %r, 'used': 1, 'unit': 'tokens'}]\n" % FAKE)
        self.accounts({"withkey:a": {"secret": '"item-a"'}, "echo:a": {}, "name:a": {}})
        out = self.results(self.run_cli(["withkey:a", "echo:a", "name:a"]))
        self.assertEqual(out[1]["error"], "seen *** here")
        self.assertEqual(out[2]["error"], "provider output contained a secret")

    def test_slow_keychain_lookup_does_not_delay_another_spec(self):
        self.security({"slow": "echo $$ > %s; exec sleep 30" % self.pidfile, "fast": FAKE})
        self.provider("stub", GOOD)
        self.accounts({"stub:slow": {"secret": '"slow"'}, "stub:fast": {"secret": '"fast"'}, "stub:plain": {}})
        start = time.monotonic()
        out = self.results(self.run_cli(["stub:slow", "stub:fast", "stub:plain"], timeout="2"))
        self.assertLess(time.monotonic() - start, 6)
        self.assertTrue(out[1]["ok"] and out[2]["ok"])
        self.assertIn(out[0]["error"], ("timeout", "keychain lookup timed out: slow"))
        with open(self.pidfile) as handle:
            self.assertTrue(gone(int(handle.read())))

    def test_lookup_over_five_seconds_is_killed(self):
        self.security({"slow": "exec sleep 30"})
        self.provider("stub", GOOD)
        self.accounts({"stub:slow": {"secret": '"slow"'}})
        start = time.monotonic()
        out = self.results(self.run_cli(["stub:slow"], timeout="30"))
        self.assertLess(time.monotonic() - start, 8)
        self.assertEqual(out[0]["error"], "keychain lookup timed out: slow")

    def test_failed_lookup_output_is_registered(self):
        make_stub(self.dir, "security", "echo %s\nexit 3" % FAKE)
        self.provider("withkey", GOOD)
        self.provider("name", "def fetch(a):\n    return [{'name': %r, 'used': 1, 'unit': 'tokens'}]\n" % FAKE)
        self.accounts({"withkey:a": {"secret": '"item-a"'}, "name:a": {}})
        out = self.results(self.run_cli(["withkey:a", "name:a"]))
        self.assertEqual(out[0]["error"], "no keychain item: item-a")
        self.assertEqual(out[1]["error"], "provider output contained a secret")

    def test_partial_password_from_a_timed_out_lookup_is_scrubbed(self):
        make_stub(self.dir, "security", "echo %s\nsleep 30 &\nexit 0" % FAKE)
        self.provider("withkey", GOOD)
        self.provider("name", "def fetch(a):\n    return [{'name': %r, 'used': 1, 'unit': 'tokens'}]\n" % FAKE)
        self.accounts({"withkey:a": {"secret": '"item-a"'}, "name:a": {}})
        out = self.results(self.run_cli(["withkey:a", "name:a"], timeout="1"))
        self.assertIn(out[0]["error"], ("timeout", "keychain lookup timed out: item-a"))
        self.assertEqual(out[1]["error"], "provider output contained a secret")

    def test_killed_lookup_publishes_its_output(self):
        make_stub(self.dir, "security", "echo %s\nexec sleep 30" % FAKE)
        self.provider("withkey", GOOD)
        self.provider("name", "def fetch(a):\n    return [{'name': %r, 'used': 1, 'unit': 'tokens'}]\n" % FAKE)
        self.accounts({"withkey:a": {"secret": '"item-a"'}, "name:a": {}})
        out = self.results(self.run_cli(["withkey:a", "name:a"], timeout="1"))
        self.assertEqual(out[1]["error"], "provider output contained a secret")

    def test_secret_never_printed(self):
        self.security({"item-a": FAKE})
        self.provider("stub", "def fetch(a):\n    raise RuntimeError(a['secret'])\n")
        self.accounts({"stub:one": {"secret": '"item-a"'}})
        run = self.run_cli(["stub:one"])
        self.assertNotIn(FAKE, run.stdout)
        self.assertNotIn(FAKE, run.stderr)

    def test_provider_output_is_isolated(self):
        noise = (
            "import os, subprocess, sys\n"
            "def noise():\n"
            "    print('out FAKE-SECRET-900')\n"
            "    sys.stderr.write('err FAKE-SECRET-900\\n')\n"
            "    print('x FAKE-SECRET-900', file=sys.__stdout__)\n"
            "    os.write(1, b'raw1 FAKE-SECRET-900\\n')\n"
            "    os.write(2, b'raw2 FAKE-SECRET-900\\n')\n"
            "    os.system('echo FAKE-SECRET-900')\n"
            "    subprocess.run(['sh', '-c', 'echo FAKE-SECRET-900; echo FAKE-SECRET-900 >&2'])\n"
            "noise()\n"
            "def fetch(a):\n    noise()\n    return [%r]\n" % meter()
        )
        self.provider("noisy", noise)
        self.accounts({"noisy:a": {}})
        run = self.run_cli(["noisy:a"])
        self.assertEqual(json.loads(run.stdout)["results"][0]["ok"], True)
        self.assertEqual(run.stdout, json.dumps(json.loads(run.stdout), indent=2) + "\n")
        self.assertNotIn(FAKE, run.stdout + run.stderr)
        self.assertEqual(run.stderr, "")

    def path(self, name):
        return os.path.join(self.dir, name)

    def hook(self, body, name="hook.sh"):
        return '["%s"]' % make_stub(self.dir, name, body)

    def lines(self, name):
        try:
            with open(self.path(name)) as handle:
                return len(handle.read().splitlines())
        except FileNotFoundError:
            return 0

    def expiring(self, need_secret=None, name="stub", message="claude login expired"):
        check = "" if need_secret is None else " and a.get('secret') == %r" % need_secret
        self.provider(
            name,
            "import os\n"
            "from ai_usage import LoginExpired\n"
            "def fetch(a):\n"
            "    open(%r, 'a').write('x\\n')\n"
            "    if os.path.exists(%r)%s:\n"
            "        return [{'name': 'm', 'used': 1, 'limit': 4, 'unit': 'tokens', 'resets_at': None}]\n"
            "    raise LoginExpired(%r)\n" % (self.path("calls"), self.path("marker"), check, message),
        )

    def counting_security(self, second):
        make_stub(
            self.dir,
            "security",
            "n=$(cat %s 2>/dev/null || echo 0)\nn=$((n+1))\necho $n > %s\n"
            'if [ "$n" = 1 ]; then echo old; else %s; fi' % (self.path("count"), self.path("count"), second),
        )

    def renewing_hook(self):
        return self.hook("touch %s\necho x >> %s" % (self.path("marker"), self.path("counter")))

    def test_expired_login_runs_the_hook_and_retries_with_a_fresh_password(self):
        self.expiring(need_secret="new")
        self.counting_security("echo new")
        self.accounts({"stub:one": {"secret": '"item-a"', "login": self.renewing_hook()}})
        start = time.monotonic()
        out = self.results(self.run_cli(["stub:one"], timeout="20"))
        self.assertLess(time.monotonic() - start, 20)
        self.assertTrue(out[0]["ok"])
        self.assertEqual(out[0]["meters"][0]["name"], "m")
        self.assertEqual(self.lines("counter"), 1)
        self.assertEqual(self.lines("calls"), 2)

    def test_second_expiry_gets_the_login_suffix(self):
        self.provider("stub", "from ai_usage import LoginExpired\ndef fetch(a):\n    raise LoginExpired('claude login expired')\n")
        self.accounts({"stub:one": {"login": self.renewing_hook()}})
        out = self.results(self.run_cli(["stub:one"]))
        self.assertEqual(out[0], {"spec": "stub:one", "ok": False, "error": "claude login expired; run: ai-usage login stub:one"})
        self.assertEqual(self.lines("counter"), 1)

    def test_failed_hooks_give_the_suffix(self):
        self.expiring()
        cases = {
            "exit": self.hook("exit 1"),
            "missing": '["%s"]' % self.path("nowhere.sh"),
        }
        for label, login in cases.items():
            with self.subTest(label):
                self.accounts({"stub:one": {"login": login}})
                out = self.results(self.run_cli(["stub:one"]))
                self.assertEqual(out[0]["error"], "claude login expired; run: ai-usage login stub:one")

    def test_hook_running_at_the_deadline_is_killed_and_gives_the_suffix(self):
        self.expiring()
        self.accounts({"stub:one": {"login": self.hook("echo $$ > %s\nexec sleep 30" % self.pidfile)}})
        start = time.monotonic()
        out = self.results(self.run_cli(["stub:one"], timeout="2"))
        self.assertLess(time.monotonic() - start, 8)
        self.assertEqual(out[0]["error"], "claude login expired; run: ai-usage login stub:one")
        with open(self.pidfile) as handle:
            self.assertTrue(gone(int(handle.read())))

    def test_login_auto_false_runs_no_hook(self):
        self.expiring()
        self.accounts({"stub:one": {"login": self.renewing_hook(), "login_auto": "false"}})
        out = self.results(self.run_cli(["stub:one"]))
        self.assertEqual(out[0]["error"], "claude login expired; run: ai-usage login stub:one")
        self.assertFalse(os.path.exists(self.path("counter")))

    def test_login_auto_ask_runs_no_hook(self):
        self.expiring()
        self.accounts({"stub:one": {"login": self.renewing_hook(), "login_auto": '"ask"'}})
        out = self.results(self.run_cli(["stub:one"]))
        self.assertEqual(out[0]["error"], "claude login expired; run: ai-usage login stub:one")
        self.assertFalse(os.path.exists(self.path("counter")))
        self.assertFalse(os.path.exists(self.path("marker")))

    def test_login_auto_ask_without_a_login_key_leaves_the_message_unchanged(self):
        self.expiring()
        self.accounts({"stub:one": {"login_auto": '"ask"'}})
        out = self.results(self.run_cli(["stub:one"]))
        self.assertEqual(out[0]["error"], "claude login expired")

    def test_no_login_key_leaves_the_message_unchanged(self):
        self.expiring()
        for table in ({}, {"login_auto": "false"}):
            with self.subTest(table):
                self.accounts({"stub:one": table})
                out = self.results(self.run_cli(["stub:one"]))
                self.assertEqual(out[0]["error"], "claude login expired")

    def test_hook_output_is_discarded_and_stdin_is_closed(self):
        self.expiring()
        body = "echo %s\necho %s >&2\ncat > %s\ntouch %s" % (FAKE, FAKE, self.path("stdin"), self.path("marker"))
        self.accounts({"stub:one": {"login": self.hook(body)}})
        run = self.run_cli(["stub:one"])
        out = self.results(run)
        self.assertNotIn(FAKE, run.stdout + run.stderr)
        self.assertTrue(out[0]["ok"])
        with open(self.path("stdin")) as handle:
            self.assertEqual(handle.read(), "")

    def test_noisy_hook_does_not_block(self):
        self.expiring()
        body = "head -c 10000000 /dev/zero | tr '\\0' x\nhead -c 10000000 /dev/zero | tr '\\0' x >&2\ntouch %s" % self.path("marker")
        self.accounts({"stub:one": {"login": self.hook(body)}})
        out = self.results(self.run_cli(["stub:one"]))
        self.assertTrue(out[0]["ok"])

    def test_post_hook_password_is_redacted(self):
        self.provider(
            "stub",
            "import os\nfrom ai_usage import LoginExpired\n"
            "def fetch(a):\n"
            "    if not os.path.exists(%r):\n        raise LoginExpired('claude login expired')\n"
            "    raise RuntimeError('seen ' + a['secret'])\n" % self.path("marker"),
        )
        self.counting_security("echo %s" % FAKE)
        self.accounts({"stub:one": {"secret": '"item-a"', "login": self.renewing_hook()}})
        run = self.run_cli(["stub:one"])
        out = self.results(run)
        self.assertEqual(out[0]["error"], "seen ***")
        self.assertNotIn(FAKE, run.stdout + run.stderr)

    def test_multiline_post_hook_password_is_redacted(self):
        self.provider(
            "stub",
            "import os\nfrom ai_usage import LoginExpired\n"
            "def fetch(a):\n"
            "    if not os.path.exists(%r):\n        raise LoginExpired('claude login expired')\n"
            "    raise RuntimeError(a['secret'])\n" % self.path("marker"),
        )
        self.counting_security("printf 'first-%s\\nsecond-%s\\n'" % (FAKE, FAKE))
        self.accounts({"stub:one": {"secret": '"item-a"', "login": self.renewing_hook()}})
        run = self.run_cli(["stub:one"])
        out = self.results(run)
        self.assertEqual(out[0]["error"], "***")
        self.assertNotIn("first-" + FAKE, run.stdout)
        self.assertNotIn("second-" + FAKE, run.stdout)

    def test_blank_first_line_reads_the_class_name(self):
        self.provider("stub", "def fetch(a):\n    raise RuntimeError('\\nexplanation')\n")
        self.provider("empty", "def fetch(a):\n    raise RuntimeError()\n")
        self.accounts({"stub:one": {}, "empty:one": {}})
        out = self.results(self.run_cli(["stub:one", "empty:one"]))
        self.assertEqual(out[0]["error"], "RuntimeError")
        self.assertEqual(out[1]["error"], "RuntimeError")

    def test_ordinary_second_error_has_no_suffix(self):
        self.provider(
            "stub",
            "import os\nfrom ai_usage import LoginExpired\n"
            "def fetch(a):\n"
            "    if not os.path.exists(%r):\n        raise LoginExpired('claude login expired')\n"
            "    raise RuntimeError('boom')\n" % self.path("marker"),
        )
        self.accounts({"stub:one": {"login": self.renewing_hook()}})
        out = self.results(self.run_cli(["stub:one"]))
        self.assertEqual(out[0]["error"], "boom")

    def test_each_expired_account_runs_its_own_hook_once(self):
        self.expiring()
        hook_a = self.hook("echo x >> %s\ntouch %s" % (self.path("a"), self.path("marker")), "a.sh")
        hook_b = self.hook("echo x >> %s\ntouch %s" % (self.path("b"), self.path("marker")), "b.sh")
        self.accounts({"stub:a": {"login": hook_a}, "stub:b": {"login": hook_b}})
        out = self.results(self.run_cli(["stub:a", "stub:b"]))
        self.assertTrue(all(entry["ok"] for entry in out))
        self.assertEqual((self.lines("a"), self.lines("b")), (1, 1))

    def test_slow_hook_does_not_delay_another_account(self):
        self.expiring()
        self.provider(
            "quick",
            "import time\ndef fetch(a):\n    open(%r, 'w').write(repr(time.time()))\n"
            "    return [{'name': 'm', 'used': 1, 'limit': 4, 'unit': 'tokens', 'resets_at': None}]\n" % self.path("quick"),
        )
        slow = self.hook("sleep 2\ntouch %s\necho x >> %s\npython3 -c \"import time;open('%s','w').write(repr(time.time()))\"" % (self.path("marker"), self.path("counter"), self.path("slowend")))
        self.accounts({"stub:one": {"login": slow}, "quick:one": {}})
        out = self.results(self.run_cli(["stub:one", "quick:one"], timeout="20"))
        self.assertTrue(out[1]["ok"])
        with open(self.path("quick")) as quick, open(self.path("slowend")) as slowend:
            self.assertLess(float(quick.read()), float(slowend.read()))

    def test_duplicate_specs_share_one_hook(self):
        self.provider(
            "stub",
            "import os, time\nfrom ai_usage import LoginExpired\n"
            "def fetch(a):\n"
            "    if os.path.exists(%r):\n"
            "        return [{'name': 'm', 'used': 1, 'limit': 4, 'unit': 'tokens', 'resets_at': None}]\n"
            "    try:\n        fd = os.open(%r, os.O_CREAT | os.O_EXCL)\n    except FileExistsError:\n"
            "        time.sleep(0.8)\n"
            "    raise LoginExpired('claude login expired')\n" % (self.path("marker"), self.path("first")),
        )
        self.accounts({"stub:one": {"login": self.renewing_hook()}})
        out = self.results(self.run_cli(["stub:one", "stub:one"], timeout="20"))
        self.assertEqual([entry["ok"] for entry in out], [True, True])
        self.assertEqual(self.lines("counter"), 1)

    def test_refresh_password_from_a_timed_out_lookup_is_scrubbed(self):
        self.expiring()
        self.provider("name", "def fetch(a):\n    return [{'name': %r, 'used': 1, 'unit': 'tokens'}]\n" % FAKE)
        self.counting_security("echo %s; exec sleep 30" % FAKE)
        self.accounts({"stub:one": {"secret": '"item-a"', "login": self.renewing_hook()}, "name:one": {}})
        run = self.run_cli(["stub:one", "name:one"], timeout="3")
        out = self.results(run)
        self.assertNotIn(FAKE, run.stdout + run.stderr)
        self.assertIn(out[1]["error"], ("provider output contained a secret", "output withheld: a keychain lookup did not finish"))

    def test_missing_item_after_the_hook_does_not_reuse_the_old_password(self):
        self.expiring(need_secret="old")
        self.counting_security("exit 44")
        self.accounts({"stub:one": {"secret": '"item-a"', "login": self.renewing_hook()}})
        out = self.results(self.run_cli(["stub:one"]))
        self.assertEqual(out[0]["error"], "no keychain item: item-a")

    def test_login_command_runs_the_hook_on_the_terminal_and_exits_with_its_status(self):
        self.accounts({"stub:one": {"login": self.hook("echo hello\nexit 7")}})
        run = self.run_cli(["login", "stub:one"])
        self.assertEqual(run.returncode, 7)
        self.assertEqual(run.stdout, "hello\n")
        self.assertEqual(run.stderr, "")

    def test_login_command_runs_a_hook_that_login_auto_disabled(self):
        self.accounts({"stub:one": {"login": self.hook("echo hello"), "login_auto": "false"}})
        run = self.run_cli(["login", "stub:one"])
        self.assertEqual((run.returncode, run.stdout), (0, "hello\n"))

    def test_login_command_has_no_deadline(self):
        self.accounts({"stub:one": {"login": self.hook("sleep 3\necho done")}})
        run = self.run_cli(["login", "stub:one"], timeout="1")
        self.assertEqual((run.returncode, run.stdout), (0, "done\n"))

    def test_login_command_reads_no_keychain_item(self):
        make_stub(self.dir, "security", "echo x >> %s\necho pw" % self.path("security-calls"))
        self.accounts({"stub:one": {"secret": '"item-a"', "login": self.hook("echo hello")}})
        run = self.run_cli(["login", "stub:one"])
        self.assertEqual(run.returncode, 0)
        self.assertFalse(os.path.exists(self.path("security-calls")))

    def test_login_command_reports_a_signal_as_128_plus_the_number(self):
        self.accounts({"stub:one": {"login": self.hook("kill -TERM $$")}})
        self.assertEqual(self.run_cli(["login", "stub:one"]).returncode, 143)

    def test_login_command_with_a_hook_that_cannot_start_exits_1(self):
        self.accounts({"stub:one": {"login": '["%s"]' % self.path("nowhere.sh")}})
        run = self.run_cli(["login", "stub:one"])
        self.assertEqual(run.returncode, 1)
        self.assertEqual(run.stdout, "")
        self.assertEqual(run.stderr, "ai-usage: cannot start the login hook for stub:one\n")

    def test_login_command_bad_invocations_exit_2_with_one_line(self):
        self.accounts({"stub:one": {}, "stub:hooked": {"login": self.hook("echo hello")}})
        cases = (
            (["login"], "ai-usage: login takes exactly one provider:account spec\n"),
            (["login", "a:b", "c:d"], "ai-usage: login takes exactly one provider:account spec\n"),
            (["login", "Bad"], "ai-usage: not a provider:account spec\n"),
            (["login", "stub:nobody"], "ai-usage: unknown account: stub:nobody\n"),
            (["login", "stub:one"], "ai-usage: stub:one has no login hook\n"),
        )
        for specs, line in cases:
            with self.subTest(specs):
                run = self.run_cli(specs)
                self.assertEqual(run.returncode, 2)
                self.assertEqual(run.stdout, "")
                self.assertEqual(run.stderr, line)

    def test_login_command_with_a_bad_accounts_file_exits_2(self):
        self.write("accounts.toml", "accounts = = 1\n")
        run = self.run_cli(["login", "stub:one"])
        self.assertEqual(run.returncode, 2)
        self.assertEqual(run.stdout, "")
        self.assertIn("accounts file", run.stderr)

    def test_login_command_takes_options_before_the_word_login_only(self):
        self.accounts({"stub:one": {"login": self.hook("echo hello")}})
        run = self.run_cli(["login", "stub:one"])
        self.assertEqual((run.returncode, run.stdout), (0, "hello\n"))
        after = subprocess.run(
            [sys.executable, "-I", SCRIPT, "login", "--accounts", self.accounts_path, "stub:one"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(after.returncode, 2)
        self.assertEqual(after.stdout, "")
        self.assertIn("usage", after.stderr.lower())


class RunSpecs(Base):
    def setUp(self):
        super().setUp()
        self.providers = os.path.join(self.dir, "providers")
        os.mkdir(self.providers)

    def provider(self, name, body):
        with open(os.path.join(self.providers, name + ".py"), "w") as handle:
            handle.write(body)

    def marker_provider(self, name, body=GOOD):
        marker = os.path.join(self.dir, name + ".marker")
        self.provider(name, "open(%r, 'w').close()\n" % marker + body)
        return marker

    def test_nothing_starts_after_the_budget_expires(self):
        markers = [self.marker_provider("stub%d" % i) for i in (1, 2, 3)]
        accounts = {"stub%d:a" % i: {} for i in (1, 2, 3)}
        clock = StepClock([0, 4, 8, 12, 16, 20, 24, 28], delay_from=12)
        out = ai_usage.run_specs(list(accounts), accounts, self.providers, 10, clock=clock)
        self.assertEqual(out[2], {"spec": "stub3:a", "ok": False, "error": "timeout"})
        self.assertFalse(os.path.exists(markers[2]))
        self.assertTrue(os.path.exists(markers[0]))

    def test_lookup_finishing_after_the_deadline_starts_no_provider(self):
        make_stub(self.dir, "security", "echo %s" % FAKE)
        marker = self.marker_provider("stub")
        accounts = {"stub:a": {"secret": "item-a"}}
        clock = StepClock([0, 5, 11, 12, 13, 14], delay_from=11)
        out = ai_usage.run_specs(["stub:a"], accounts, self.providers, 10, clock=clock)
        self.assertEqual(out, [{"spec": "stub:a", "ok": False, "error": "timeout"}])
        self.assertFalse(os.path.exists(marker))

    def test_on_time_result_is_not_a_timeout(self):
        self.provider("stub", GOOD)
        clock = StepClock([0, 1, 11, 12, 13], delay_from=11)
        out = ai_usage.run_specs(["stub:a"], {"stub:a": {}}, self.providers, 10, clock=clock)
        self.assertEqual(out, [{"spec": "stub:a", **ENTRY}])

    def test_password_read_at_the_deadline_is_scrubbed_from_another_entry(self):
        make_stub(self.dir, "security", "echo %s" % FAKE)
        self.provider("withkey", GOOD)
        self.provider("name", "def fetch(a):\n    return [{'name': %r, 'used': 1, 'unit': 'tokens'}]\n" % FAKE)
        accounts = {"withkey:a": {"secret": "item-a"}, "name:a": {}}
        clock = StepClock([0, 5, 6, 11, 12, 13, 14], delay_from=11)
        out = ai_usage.run_specs(["withkey:a", "name:a"], accounts, self.providers, 10, clock=clock)
        self.assertEqual(out[0]["error"], "timeout")
        self.assertEqual(out[1], {"spec": "name:a", "ok": False, "error": "provider output contained a secret"})

    def test_result_finishing_just_after_deadline_is_timeout(self):
        self.provider("late", "import time\ndef fetch(a):\n    time.sleep(0.35)\n    return [%r]\n" % meter())
        out = ai_usage.run_specs(["late:a"], {"late:a": {}}, self.providers, 0.3)
        time.sleep(0.5)
        self.assertEqual(out, [{"spec": "late:a", "ok": False, "error": "timeout"}])

    def test_thread_start_failure_is_per_entry(self):
        self.provider("stub", GOOD)
        real = threading.Thread.start
        calls = []

        def flaky(thread):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("can't start new thread")
            return real(thread)

        with mock.patch.object(threading.Thread, "start", flaky):
            out = ai_usage.run_specs(["stub:a", "stub:b"], {"stub:a": {}, "stub:b": {}}, self.providers, 5)
        self.assertEqual(out[0], {"spec": "stub:a", "ok": False, "error": "could not start thread"})
        self.assertEqual(out[1], {"spec": "stub:b", **ENTRY})

    def test_lookup_paused_after_reading_prints_fixed_text(self):
        make_stub(self.dir, "security", "echo %s" % FAKE)
        self.provider("withkey", GOOD)
        self.provider("err", "def fetch(a):\n    raise RuntimeError('has %s')\n" % FAKE)
        self.provider("name", "def fetch(a):\n    return [{'name': %r, 'used': 1, 'unit': 'tokens'}]\n" % FAKE)
        self.provider("nokey", "def fetch(a):\n    raise RuntimeError('no keychain item: %s')\n" % FAKE)
        accounts = {"withkey:a": {"secret": "item-a"}, "err:a": {}, "name:a": {}, "nokey:a": {}}
        real = ai_usage.run_child

        def slow(*args, **kwargs):
            result = real(*args, **kwargs)
            time.sleep(3)
            return result

        withheld = "output withheld: a keychain lookup did not finish"
        with mock.patch.object(ai_usage, "run_child", slow):
            out = ai_usage.run_specs(list(accounts), accounts, self.providers, 0.5)
        self.assertEqual(out[0], {"spec": "withkey:a", "ok": False, "error": "timeout"})
        for entry in out[1:]:
            self.assertEqual(entry["error"], withheld)
        self.assertNotIn(FAKE, json.dumps(out))

    def expired_provider(self, name="stub", message="claude login expired"):
        calls = os.path.join(self.dir, "calls")
        self.provider(
            name,
            "from ai_usage import LoginExpired\n"
            "def fetch(a):\n    open(%r, 'a').write('x\\n')\n    raise LoginExpired(%r)\n" % (calls, message),
        )
        return calls

    def count(self, path):
        try:
            with open(path) as handle:
                return len(handle.read().splitlines())
        except FileNotFoundError:
            return 0

    def hook_clock(self, after):
        class Clock:
            now = 0.0

            def __call__(self):
                return self.now

        clock = Clock()
        real = ai_usage.run_child

        def fake(argv, timeout, merge_stderr=False, bounded=None):
            if bounded is None:
                return real(argv, timeout, merge_stderr)
            clock.now = after
            return 0, None

        return clock, fake

    def test_hook_that_succeeds_with_no_time_to_retry_gives_timeout(self):
        calls = self.expired_provider()
        clock, fake = self.hook_clock(10.0)
        accounts = {"stub:a": {"login": ["/usr/bin/true"]}}
        with mock.patch.object(ai_usage, "run_child", fake):
            out = ai_usage.run_specs(["stub:a"], accounts, self.providers, 10, clock=clock)
        self.assertEqual(out, [{"spec": "stub:a", "ok": False, "error": "timeout"}])
        self.assertEqual(self.count(calls), 1)

    def test_hook_wait_that_ran_past_the_deadline_gives_the_suffix(self):
        calls = self.expired_provider()
        clock, fake = self.hook_clock(11.0)
        accounts = {"stub:a": {"login": ["/usr/bin/true"]}}
        with mock.patch.object(ai_usage, "run_child", fake):
            out = ai_usage.run_specs(["stub:a"], accounts, self.providers, 10, clock=clock)
        self.assertEqual(out, [{"spec": "stub:a", "ok": False, "error": "claude login expired; run: ai-usage login stub:a"}])
        self.assertEqual(self.count(calls), 1)

    def test_hook_mode_never_launches_after_the_deadline(self):
        marker = os.path.join(self.dir, "ran")
        with self.assertRaises(ai_usage.ChildTimeout) as caught:
            ai_usage.run_child(["sh", "-c", "touch " + marker], 0, bounded=(5.0, lambda: 6.0))
        self.assertEqual(caught.exception.partial, b"")
        time.sleep(0.3)
        self.assertFalse(os.path.exists(marker))

    def test_hook_mode_kills_a_child_that_outlives_the_deadline(self):
        pidfile = os.path.join(self.dir, "pid")
        deadline = time.monotonic() + 0.4
        with self.assertRaises(ai_usage.ChildTimeout) as caught:
            ai_usage.run_child(["sh", "-c", "echo $$ > %s; exec sleep 30" % pidfile], 0, bounded=(deadline, time.monotonic))
        self.assertEqual(caught.exception.partial, b"")
        with open(pidfile) as handle:
            self.assertTrue(gone(int(handle.read())))

    def test_hook_mode_launch_that_returns_after_the_deadline_is_killed(self):
        marker = os.path.join(self.dir, "ran")
        real = subprocess.Popen

        def slow_popen(*args, **kwargs):
            proc = real(*args, **kwargs)
            if args[0][0] == "sh":
                time.sleep(0.6)
            return proc

        deadline = time.monotonic() + 0.3
        with mock.patch.object(subprocess, "Popen", slow_popen):
            with self.assertRaises(ai_usage.ChildTimeout) as caught:
                ai_usage.run_child(["sh", "-c", "sleep 1; touch " + marker], 0, bounded=(deadline, time.monotonic))
        self.assertEqual(caught.exception.partial, b"")
        time.sleep(1.4)
        self.assertFalse(os.path.exists(marker))

    def test_hook_mode_refused_during_shutdown_does_not_touch_a_missing_pipe(self):
        real = subprocess.Popen

        def closing(*args, **kwargs):
            proc = real(*args, **kwargs)
            if args[0][0] == "sleep":
                ai_usage._state["closing"] = True
            return proc

        with mock.patch.dict(ai_usage._state, {}):
            with mock.patch.object(subprocess, "Popen", closing):
                with self.assertRaises(ai_usage.ChildTimeout) as caught:
                    ai_usage.run_child(["sleep", "30"], 0, bounded=(time.monotonic() + 10, time.monotonic))
        self.assertEqual(caught.exception.partial, b"")

    def test_pipe_mode_still_recovers_partial_output(self):
        with self.assertRaises(ai_usage.ChildTimeout) as caught:
            ai_usage.run_child(["sh", "-c", "echo partial; exec sleep 30"], 0.5)
        self.assertEqual(caught.exception.partial.strip(), b"partial")

    def worker_start_fails_at(self, number):
        self.provider("ok", GOOD)
        self.expired_provider("exp")
        make_stub(self.dir, "security", "echo pw")
        accounts = {"ok:a": {}, "exp:a": {"secret": "item-a", "login": ["/usr/bin/true"]}}
        real = threading.Thread.start
        calls = []

        def flaky(thread):
            calls.append(1)
            if len(calls) == number:
                raise RuntimeError("can't start new thread")
            return real(thread)

        with mock.patch.object(threading.Thread, "start", flaky):
            return ai_usage.run_specs(["ok:a", "exp:a"], accounts, self.providers, 5)

    def test_hook_worker_start_failure_gives_the_suffix(self):
        out = self.worker_start_fails_at(4)
        self.assertEqual(out[0], {"spec": "ok:a", **ENTRY})
        self.assertEqual(out[1], {"spec": "exp:a", "ok": False, "error": "claude login expired; run: ai-usage login exp:a"})

    def test_refresh_worker_start_failure_is_per_entry(self):
        out = self.worker_start_fails_at(5)
        self.assertEqual(out[0], {"spec": "ok:a", **ENTRY})
        self.assertEqual(out[1], {"spec": "exp:a", "ok": False, "error": "could not start thread"})

    def test_refresh_stalled_before_publishing_withholds_other_output(self):
        self.expired_provider("exp")
        self.provider("name", "def fetch(a):\n    return [{'name': %r, 'used': 1, 'unit': 'tokens'}]\n" % FAKE)
        count = os.path.join(self.dir, "count")
        make_stub(
            self.dir,
            "security",
            "n=$(cat %s 2>/dev/null || echo 0)\nn=$((n+1))\necho $n > %s\nif [ \"$n\" = 1 ]; then echo old; else echo %s; fi" % (count, count, FAKE),
        )
        accounts = {"exp:a": {"secret": "item-a", "login": ["/usr/bin/true"]}, "name:a": {}}
        real = ai_usage.run_child
        seen = []

        def slow(*args, **kwargs):
            result = real(*args, **kwargs)
            if args[0][0] == "security":
                seen.append(1)
                if len(seen) > 1:
                    time.sleep(3)
            return result

        with mock.patch.object(ai_usage, "run_child", slow):
            out = ai_usage.run_specs(list(accounts), accounts, self.providers, 1.5)
        self.assertEqual(out[0], {"spec": "exp:a", "ok": False, "error": "timeout"})
        self.assertEqual(out[1]["error"], "output withheld: a keychain lookup did not finish")
        self.assertNotIn(FAKE, json.dumps(out))

    def test_expiry_message_is_held_back_while_a_lookup_is_unfinished(self):
        make_stub(self.dir, "security", "echo %s" % FAKE)
        self.provider("withkey", GOOD)
        self.expired_provider("exp", "has " + FAKE)
        real = ai_usage.run_child

        def slow(*args, **kwargs):
            result = real(*args, **kwargs)
            if args[0][0] == "security":
                time.sleep(3)
            return result

        tables = ({}, {"login": ["/usr/bin/true"]}, {"login": ["/usr/bin/true"], "login_auto": False})
        for table in tables:
            with self.subTest(table):
                accounts = {"withkey:a": {"secret": "item-a"}, "exp:a": table}
                with mock.patch.object(ai_usage, "run_child", slow):
                    out = ai_usage.run_specs(list(accounts), accounts, self.providers, 0.5)
                self.assertEqual(out[1]["error"], "output withheld: a keychain lookup did not finish")
                self.assertNotIn(FAKE, json.dumps(out))

    def ask_accounts(self, *specs, **tables):
        return {spec: {"login": ["/usr/bin/true"], "login_auto": "ask", **tables.get(spec.replace(":", "_"), {})} for spec in specs}

    def test_asks_list_the_typed_expiries_in_row_order_with_repeats(self):
        self.provider("ordinary", "def fetch(a):\n    raise RuntimeError('x; run: ai-usage login ordinary:a')\n")
        self.expired_provider("exp")
        accounts = {
            **self.ask_accounts("ordinary:a", "exp:a"),
            "exp:b": {"login": ["/usr/bin/true"]},
        }
        info = {}
        specs = ["exp:a", "ordinary:a", "exp:a", "exp:b"]
        out = ai_usage.run_specs(specs, accounts, self.providers, 10, info=info)
        self.assertEqual(info["asks"], ["exp:a", "exp:a"])
        self.assertEqual(out[1]["error"], "x; run: ai-usage login ordinary:a")
        self.assertEqual(out[0]["error"], "claude login expired; run: ai-usage login exp:a")

    def test_an_ask_entry_withheld_by_an_unfinished_lookup_is_not_asked(self):
        make_stub(self.dir, "security", "echo %s" % FAKE)
        self.provider("withkey", GOOD)
        self.expired_provider("exp")
        real = ai_usage.run_child

        def slow(*args, **kwargs):
            result = real(*args, **kwargs)
            if args[0][0] == "security":
                time.sleep(3)
            return result

        accounts = {"withkey:a": {"secret": "item-a"}, **self.ask_accounts("exp:a")}
        info = {}
        with mock.patch.object(ai_usage, "run_child", slow):
            out = ai_usage.run_specs(list(accounts), accounts, self.providers, 0.5, info=info)
        self.assertEqual(out[1]["error"], "output withheld: a keychain lookup did not finish")
        self.assertEqual(info["asks"], [])

    def test_hooks_false_runs_no_hook_and_gives_the_suffix(self):
        self.expired_provider("exp")
        marker = os.path.join(self.dir, "ran")
        accounts = {"exp:a": {"login": ["/usr/bin/touch", marker]}}
        out = ai_usage.run_specs(["exp:a"], accounts, self.providers, 10, hooks=False)
        self.assertEqual(out[0]["error"], "claude login expired; run: ai-usage login exp:a")
        self.assertFalse(os.path.exists(marker))

    def test_raw_entries_keep_the_whole_error_before_scrubbing(self):
        self.provider("multi", "def fetch(a):\n    raise RuntimeError('first\\nsecond')\n")
        self.expired_provider("exp")
        accounts = {"multi:a": {}, **self.ask_accounts("exp:a")}
        info = {}
        out = ai_usage.run_specs(["multi:a", "exp:a"], accounts, self.providers, 10, info=info)
        self.assertEqual(out[0]["error"], "first")
        self.assertEqual(info["raw"][0], {"entry": {"spec": "multi:a", "ok": False, "error": "first\nsecond"}, "suffix": ""})
        self.assertEqual(info["raw"][1]["suffix"], "; run: ai-usage login exp:a")
        self.assertEqual(info["raw"][1]["entry"]["error"], "claude login expired")
        for entry, raw in zip(out, info["raw"]):
            self.assertEqual(ai_usage.finish_entry(raw["entry"], info["secrets"], raw["suffix"]), entry)

    def test_raw_entries_for_a_timeout_and_a_withheld_entry_stand_as_they_are(self):
        self.provider("late", "import time\ndef fetch(a):\n    time.sleep(30)\n")
        info = {}
        out = ai_usage.run_specs(["late:a"], {"late:a": {}}, self.providers, 0.3, info=info)
        self.assertEqual(out[0]["error"], "timeout")
        self.assertEqual(info["raw"], [{"entry": {"spec": "late:a", "ok": False, "error": "timeout"}, "suffix": ""}])

    def test_secrets_hold_what_the_keychain_returned(self):
        make_stub(self.dir, "security", "echo %s" % FAKE)
        self.provider("withkey", GOOD)
        info = {}
        ai_usage.run_specs(["withkey:a"], {"withkey:a": {"secret": "item-a"}}, self.providers, 10, info=info)
        self.assertTrue(any(FAKE in text for text in info["secrets"]), info["secrets"])

    def test_finish_entry_scrubs_the_whole_error_then_cuts_and_adds_the_suffix(self):
        entry = {"spec": "a:b", "ok": False, "error": "head " + FAKE + "\nmore"}
        done = ai_usage.finish_entry(entry, [FAKE + "\nmore"], "; run: ai-usage login a:b")
        self.assertEqual(done, {"spec": "a:b", "ok": False, "error": "head ***; run: ai-usage login a:b"})
        self.assertEqual(ai_usage.login_suffix("a:b"), "; run: ai-usage login a:b")
        self.assertEqual(ai_usage.finish_entry({"spec": "a:b", "ok": True, "meters": []}, [], "; x"), {"spec": "a:b", "ok": True, "meters": []})


if __name__ == "__main__":
    unittest.main()
