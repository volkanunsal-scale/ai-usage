import copy
import http.client
import http.server
import json
import os
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
from unittest import mock

import ai_usage
from test_ai_usage import HERE, Base, make_stub

PROVIDERS = os.path.join(HERE, "providers")


def load(name):
    return ai_usage.load_provider(os.path.join(PROVIDERS, name + ".py"))


class Agy(Base):
    def setUp(self):
        super().setUp()
        self.agy = load("agy")

    def raised(self):
        with self.assertRaises(RuntimeError) as caught:
            self.agy.fetch({})
        message = caught.exception.args[0]
        self.assertIsInstance(message, str)
        return message

    def test_agy_nonzero_exit(self):
        make_stub(self.dir, "agy", "echo 'Error: no quota summary is available for this account' >&2\nexit 1")
        self.assertEqual(self.raised(), "Error: no quota summary is available for this account")

    def test_agy_first_line_wins_across_streams(self):
        make_stub(
            self.dir,
            "agy",
            "echo 'Error: no quota summary is available for this account'\nsleep 0.2\necho 'second line' >&2\nexit 1",
        )
        self.assertEqual(self.raised(), "Error: no quota summary is available for this account")

    def test_agy_unrecognized_message_is_not_passed_through(self):
        make_stub(self.dir, "agy", "echo 'bad " + "FAKE-SECRET-900" + " here' >&2\nexit 1")
        message = self.raised()
        self.assertEqual(message, "agy exited 1 with an unrecognized message")
        self.assertNotIn("FAKE-SECRET-900", message)

    def test_agy_nonzero_without_output(self):
        make_stub(self.dir, "agy", "exit 3")
        self.assertEqual(self.raised(), "agy exited 3 with no output")

    def test_agy_blank_first_line(self):
        make_stub(self.dir, "agy", "echo\necho 'second line'\nexit 1")
        self.assertEqual(self.raised(), "agy exited 1 with a blank first line")

    def test_agy_invalid_utf8_is_an_unrecognized_message(self):
        make_stub(self.dir, "agy", "printf 'bad \\377 byte\\n'\nexit 1")
        self.assertEqual(self.raised(), "agy exited 1 with an unrecognized message")

    def test_agy_zero_exit_is_unrecognized(self):
        make_stub(self.dir, "agy", "echo anything\nexit 0")
        self.assertEqual(self.raised(), "unrecognized agy usage output")

    def test_agy_missing_binary(self):
        with mock.patch.dict(os.environ, {"PATH": ""}):
            self.assertEqual(self.raised(), "agy binary not found")

    def test_agy_timeout(self):
        make_stub(self.dir, "agy", "exec sleep 30")
        start = time.monotonic()
        with mock.patch.object(self.agy, "LIMIT", 0.5):
            self.assertEqual(self.raised(), "agy usage timed out")
        self.assertLess(time.monotonic() - start, 3)


def budget(**overrides):
    item = {
        "principal": "si:00000000-0000-4000-8000-000000000001",
        "identityName": "someone-example",
        "type": "budget",
        "kind": "permanent",
        "value": "5000.000000",
        "window": "30d",
        "effectiveValue": "5000.0",
        "spend": "1293.1664590203",
        "remaining": "3706.8335409797",
        "resetAt": "2027-01-01T00:00:00Z",
        "status": "approved",
    }
    item.update(overrides)
    return item


class Smig(Base):
    def setUp(self):
        super().setUp()
        self.smig = load("smig")

    def serve(self, items, code=0, stderr=""):
        self.write("reply.json", json.dumps({"items": items, "total": len(items)}))
        body = "echo \"$@\" > '%s'\n" % os.path.join(self.dir, "argv")
        if stderr:
            body += "echo '%s' >&2\n" % stderr
        make_stub(self.dir, "smig", body + "cat '%s'\nexit %d" % (os.path.join(self.dir, "reply.json"), code))

    def fetch(self, account=None):
        return self.smig.fetch({} if account is None else account)

    def raised(self, account=None):
        with self.assertRaises(RuntimeError) as caught:
            self.fetch(account)
        message = caught.exception.args[0]
        self.assertIsInstance(message, str)
        return message

    def test_budget_becomes_one_usd_meter(self):
        self.serve([budget()])
        self.assertEqual(
            self.fetch(),
            [{"name": "budget", "used": 1293.17, "limit": 5000.0, "unit": "usd", "resets_at": "2027-01-01T00:00:00Z"}],
        )

    def test_the_command_is_quotas_list_as_json_with_no_limit(self):
        self.serve([budget()])
        self.fetch()
        with open(os.path.join(self.dir, "argv")) as handle:
            self.assertEqual(handle.read().strip(), "quotas list --json --limit 0")

    def test_stderr_notices_are_ignored(self):
        self.serve([budget()], stderr="smig 9.9.9 is available (you have 0.8.18).")
        self.assertEqual(len(self.fetch()), 1)

    def test_effective_value_is_preferred_and_value_is_the_fallback(self):
        self.serve([budget(effectiveValue="6000.0")])
        self.assertEqual(self.fetch()[0]["limit"], 6000.0)
        self.serve([budget(effectiveValue=None)])
        self.assertEqual(self.fetch()[0]["limit"], 5000.0)

    def test_only_approved_budgets_count(self):
        self.serve([budget(status="pending", effectiveValue="9000.0"), budget(type="rate", value="5"), budget()])
        self.assertEqual(self.fetch()[0]["limit"], 5000.0)

    def test_no_approved_budget(self):
        self.serve([budget(status="pending"), budget(type="rate")])
        self.assertEqual(self.raised(), "no approved SMIG budget found")
        self.serve([])
        self.assertEqual(self.raised(), "no approved SMIG budget found")

    def test_several_budgets_need_an_identity(self):
        self.serve([budget(identityName="one"), budget(identityName="two", effectiveValue="200.0", remaining="150.0")])
        self.assertEqual(self.raised(), "several SMIG budgets; set identity in accounts.toml")
        meters = self.fetch({"identity": "two"})
        self.assertEqual((meters[0]["limit"], meters[0]["used"]), (200.0, 50.0))
        self.assertEqual(self.raised({"identity": "nobody"}), "no approved SMIG budget found")

    def test_a_missing_reset_time_is_none(self):
        self.serve([budget(resetAt=None)])
        self.assertIsNone(self.fetch()[0]["resets_at"])

    def test_unreadable_amounts_are_a_fixed_message(self):
        for change in ({"remaining": None}, {"remaining": "lots"}, {"effectiveValue": "0", "value": "0"}):
            with self.subTest(change=change):
                self.serve([budget(**change)])
                self.assertEqual(self.raised(), "SMIG could not report the budget's spend")

    def test_spend_never_goes_below_zero(self):
        self.serve([budget(remaining="5100.0")])
        self.assertEqual(self.fetch()[0]["used"], 0.0)

    def test_unreadable_output(self):
        valid = json.dumps({"items": [budget()]})
        for body in (
            "not json",
            "[]",
            '{"items": "x"}',
            '{"nothing": 1}',
            "[" + json.dumps(budget()) + "]",
            valid + "\n" + valid,
        ):
            with self.subTest(body=body):
                make_stub(self.dir, "smig", "cat <<'EOF'\n%s\nEOF" % body)
                self.assertEqual(self.raised(), "smig returned an unreadable budget list")

    NOTICE = "echo 'smig 9.9.9 is available (you have 0.8.18). Run smig upgrade to update the smig CLI.' >&2\n"

    def expired(self, body):
        make_stub(self.dir, "smig", body)
        with self.assertRaises(ai_usage.LoginExpired) as caught:
            self.fetch()
        return str(caught.exception)

    def test_a_401_first_line_is_an_expired_login(self):
        self.assertEqual(self.expired("echo 'error (401): Jwt is expired' >&2\nexit 1"), "smig login expired")

    def test_a_401_after_the_upgrade_notice_is_an_expired_login(self):
        self.assertEqual(
            self.expired(self.NOTICE + "echo 'error (401): Jwt is expired' >&2\nexit 1"), "smig login expired"
        )

    def test_other_failures_keep_the_exit_code(self):
        bodies = (
            "echo 'error (500): upstream said (401) and error (401): again' >&2",
            "echo 'something else' >&2\necho 'error (401): Jwt is expired' >&2",
            "echo 'smig backend is available but the quota request failed' >&2\necho 'error (401): x' >&2",
            "echo 'smig 9.9.9 is available (you have no quota access' >&2\necho 'error (401): x' >&2",
            "echo 'smig 9.9.9 is available (you have 0.8.18 and then more' >&2\necho 'error (401): x' >&2",
            "echo 'smig 9.9.9 is available (you have quota)' >&2\necho 'error (401): x' >&2",
            "echo 'smig x.9 is available (you have 0.8.18)' >&2\necho 'error (401): x' >&2",
            "echo ' error (401): x' >&2",
            "",
        )
        for body in bodies:
            with self.subTest(body=body):
                make_stub(self.dir, "smig", body + "\nexit 1")
                self.assertEqual(self.raised(), "smig exited 1")

    def test_one_call_on_every_outcome(self):
        counter = os.path.join(self.dir, "calls")
        body = "echo x >> '%s'\n" % counter
        self.write("reply.json", json.dumps({"items": [budget()]}))
        runs = (
            (body + "echo 'error (401): Jwt is expired' >&2\nexit 1", ai_usage.LoginExpired),
            (body + "echo 'error (500): no' >&2\nexit 1", RuntimeError),
            (body + "cat '%s'" % os.path.join(self.dir, "reply.json"), None),
        )
        for script, error in runs:
            with self.subTest(script=script):
                if os.path.exists(counter):
                    os.remove(counter)
                make_stub(self.dir, "smig", script)
                if error is None:
                    self.fetch()
                else:
                    with self.assertRaises(error):
                        self.fetch()
                with open(counter) as handle:
                    self.assertEqual(handle.read().count("x"), 1)

    def test_a_notice_around_a_valid_budget_is_ignored(self):
        self.write("reply.json", json.dumps({"items": [budget()]}) + "\n")
        reply = "cat '%s'\n" % os.path.join(self.dir, "reply.json")
        for body in (self.NOTICE + reply, reply + self.NOTICE, self.NOTICE + reply + self.NOTICE):
            with self.subTest(body=body):
                make_stub(self.dir, "smig", body)
                self.assertEqual(len(self.fetch()), 1)

    def test_the_command_shows_the_expired_login_and_no_secret(self):
        make_stub(self.dir, "smig", "echo 'error (401): " + TOKEN + "' >&2\nexit 1")
        accounts = self.write("accounts.toml", '[accounts."smig:default"]\n')
        for fmt in ("json", "text"):
            with self.subTest(format=fmt):
                run = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        os.path.join(HERE, "ai_usage.py"),
                        "--accounts",
                        accounts,
                        "--providers",
                        PROVIDERS,
                        "--format",
                        fmt,
                        "smig:default",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertIn("smig login expired", run.stdout)
                self.assertNotIn(TOKEN, run.stdout)
                self.assertNotIn(TOKEN, run.stderr)

    def test_failure_message_has_no_output(self):
        make_stub(self.dir, "smig", "echo " + TOKEN + "\necho " + TOKEN + " >&2\nexit 3")
        message = self.raised()
        self.assertEqual(message, "smig exited 3")
        self.assertNotIn(TOKEN, message)

    def test_secret_looking_fields_are_never_echoed(self):
        self.serve([budget(identityName=TOKEN), budget(identityName="b")])
        self.assertNotIn(TOKEN, self.raised())

    def test_missing_binary(self):
        with mock.patch.dict(os.environ, {"PATH": ""}):
            self.assertEqual(self.raised(), "smig binary not found")

    def test_timeout(self):
        make_stub(self.dir, "smig", "exec sleep 30")
        start = time.monotonic()
        with mock.patch.object(self.smig, "LIMIT", 0.5):
            self.assertEqual(self.raised(), "smig quotas timed out")
        self.assertLess(time.monotonic() - start, 3)

    def test_the_budget_goes_through_the_command(self):
        self.serve([budget()])
        entry = ai_usage.run_specs(
            ["smig:default"], {"smig:default": {}}, PROVIDERS, 20
        )[0]
        self.assertTrue(entry["ok"], entry)
        self.assertEqual(entry["meters"][0]["left_percent"], 74)

    @unittest.skipUnless(os.environ.get("AI_USAGE_LIVE") == "1", "set AI_USAGE_LIVE=1")
    def test_live_smig_budget(self):
        os.environ["PATH"] = os.environ["PATH"].split(os.pathsep, 1)[1]
        meters = self.smig.fetch({})
        self.assertEqual(meters[0]["unit"], "usd")
        self.assertGreater(meters[0]["limit"], 0)


class Litellm(unittest.TestCase):
    def setUp(self):
        self.litellm = load("litellm")
        self.reply = {"status": 200, "body": json.dumps({"info": {"spend": 5.210585617499999, "max_budget": None}}), "wait": 0}
        self.seen = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.seen.append((self.path, self.headers.get("Authorization")))
                time.sleep(outer.reply["wait"])
                body = outer.reply["body"].encode()
                self.send_response(outer.reply["status"])
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        patcher = mock.patch.object(self.litellm, "BASE", "http://127.0.0.1:%d" % server.server_address[1])
        patcher.start()
        self.addCleanup(patcher.stop)

    def respond(self, info=None, **fields):
        self.reply.update(fields)
        if info is not None:
            self.reply["body"] = json.dumps({"info": info})

    def raised(self):
        with self.assertRaises(RuntimeError) as caught:
            self.litellm.fetch({})
        message = caught.exception.args[0]
        self.assertIsInstance(message, str)
        return message

    def test_spend_without_a_budget_is_a_usd_meter_with_no_limit(self):
        self.assertEqual(
            self.litellm.fetch({}),
            [{"name": "spend", "used": 5.21, "limit": None, "unit": "usd", "resets_at": None}],
        )

    def test_a_budget_gives_limit_and_reset(self):
        self.respond({"spend": 20.0, "max_budget": 100, "budget_reset_at": "2027-01-01T00:00:00Z"})
        self.assertEqual(
            self.litellm.fetch({}),
            [{"name": "spend", "used": 20.0, "limit": 100.0, "unit": "usd", "resets_at": "2027-01-01T00:00:00Z"}],
        )

    def test_the_request_is_a_plain_key_info_get_with_no_credentials(self):
        self.litellm.fetch({})
        self.assertEqual(self.seen, [("/key/info", None)])

    def test_http_errors_are_a_fixed_message(self):
        for status in (401, 404, 500):
            with self.subTest(status=status):
                self.respond(status=status, body='{"error": "%s"}' % TOKEN)
                message = self.raised()
                self.assertEqual(message, "litellm returned HTTP %d" % status)
                self.assertNotIn(TOKEN, message)

    def test_unreadable_responses(self):
        bodies = [
            "not json",
            "[]",
            "{}",
            '{"info": []}',
            json.dumps({"info": {}}),
            json.dumps({"info": {"spend": "5"}}),
            json.dumps({"info": {"spend": True}}),
            json.dumps({"info": {"spend": 1, "max_budget": "lots"}}),
        ]
        for body in bodies:
            with self.subTest(body=body):
                self.respond(body=body)
                self.assertEqual(self.raised(), "litellm returned an unreadable response")

    def test_a_forward_that_is_down_or_slow(self):
        with mock.patch.object(self.litellm, "BASE", "http://127.0.0.1:1"):
            self.assertEqual(self.raised(), "litellm forward did not answer")
        self.respond(wait=2)
        start = time.monotonic()
        with mock.patch.object(self.litellm, "TIMEOUT", 0.3):
            self.assertEqual(self.raised(), "litellm forward did not answer")
        self.assertLess(time.monotonic() - start, 1.5)

    def test_the_meter_goes_through_the_command(self):
        entry = ai_usage.run_specs(["litellm:default"], {"litellm:default": {}}, PROVIDERS, 20)[0]
        self.assertTrue(entry["ok"], entry)
        self.assertEqual(entry["meters"][0]["left_percent"], None)

    @unittest.skipUnless(os.environ.get("AI_USAGE_LIVE") == "1", "set AI_USAGE_LIVE=1")
    def test_live_litellm_key(self):
        meters = load("litellm").fetch({})
        self.assertEqual(meters[0]["unit"], "usd")


FIXTURES = os.path.join(HERE, "tests", "fixtures")
TOKEN = "FAKE-SECRET-900"


def sample(name):
    with open(os.path.join(FIXTURES, name)) as handle:
        return json.load(handle)


class Reply:
    def __init__(self, status=200, body=b"", read_error=None):
        self.status = status
        self.body = body
        self.read_error = read_error

    def read(self):
        if self.read_error:
            raise self.read_error
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class Opener:
    def __init__(self, reply=None, error=None):
        self.reply = reply
        self.error = error
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append((request, timeout))
        if self.error:
            raise self.error
        return self.reply


def ok(data):
    return Opener(Reply(200, json.dumps(data).encode()))


class Claude(unittest.TestCase):
    def setUp(self):
        self.claude = load("claude")

    def fetch(self, opener, secret=TOKEN):
        return self.claude.fetch({"secret": secret}, _open=opener)

    def message(self, opener, secret=TOKEN):
        with self.assertRaises(RuntimeError) as caught:
            self.fetch(opener, secret)
        return caught.exception.args[0]

    def test_fetch_parses_sample(self):
        meters = self.fetch(ok(sample("claude-usage-sample-personal.json")))
        self.assertEqual(
            meters,
            [{"name": "weekly", "used": 79.0, "limit": 100, "unit": "percent", "resets_at": "2026-12-21T07:00:00+00:00"}],
        )
        self.assertEqual(ai_usage.normalize_meters(meters)[0]["left_percent"], 21)

    def test_windows_without_value_are_skipped(self):
        data = sample("claude-usage-sample-personal.json")
        data["seven_day"]["utilization"] = None
        self.assertEqual(self.fetch(ok(data)), [])

    def test_windows_are_named_and_in_endpoint_order(self):
        data = {
            "five_hour": {"utilization": 10.0, "resets_at": "2026-12-19T15:00:00+00:00"},
            "seven_day": {"utilization": 20, "resets_at": None},
            "seven_day_opus": {"utilization": 30.5},
            "mystery_window": {"utilization": 1.0},
            "empty": None,
            "flag": {"utilization": True},
        }
        meters = self.fetch(ok(data))
        self.assertEqual(
            [(m["name"], m["used"], m["resets_at"]) for m in meters],
            [
                ("5-hour", 10.0, "2026-12-19T15:00:00+00:00"),
                ("weekly", 20, None),
                ("weekly opus", 30.5, None),
                ("mystery window", 1.0, None),
            ],
        )

    def test_extra_usage_becomes_usd_meter(self):
        meters = self.fetch(ok(sample("claude-usage-sample.json")))
        self.assertEqual(
            meters,
            [{"name": "extra usage", "used": 3776.01, "limit": 4000.0, "unit": "usd", "resets_at": None}],
        )
        self.assertEqual(ai_usage.normalize_meters(meters)[0]["left_percent"], 6)

    def test_extra_usage_converts_cents(self):
        data = copy.deepcopy(sample("claude-usage-sample.json"))
        data["extra_usage"].update({"used_credits": 1250, "monthly_limit": 5000, "decimal_places": 2})
        meters = self.fetch(ok(data))
        self.assertEqual((meters[0]["used"], meters[0]["limit"]), (12.5, 50.0))

    def test_extra_usage_disabled_missing_or_incomplete_gives_no_meter(self):
        base = sample("claude-usage-sample.json")
        disabled = copy.deepcopy(base)
        disabled["extra_usage"]["is_enabled"] = False
        missing = {key: value for key, value in base.items() if key != "extra_usage"}
        no_limit = copy.deepcopy(base)
        del no_limit["extra_usage"]["monthly_limit"]
        no_used = copy.deepcopy(base)
        no_used["extra_usage"]["used_credits"] = None
        for label, data in (("disabled", disabled), ("missing", missing), ("no limit", no_limit), ("no used", no_used)):
            with self.subTest(label):
                self.assertEqual([m for m in self.fetch(ok(data)) if m["unit"] == "usd"], [])

    def test_extra_usage_zero_amount(self):
        data = copy.deepcopy(sample("claude-usage-sample.json"))
        data["extra_usage"]["used_credits"] = 0
        meters = self.fetch(ok(data))
        self.assertEqual(meters[0]["used"], 0)
        self.assertEqual(meters[0]["unit"], "usd")

    def test_token_is_read_from_a_credentials_blob(self):
        blob = json.dumps({"claudeAiOauth": {"accessToken": TOKEN, "refreshToken": "other"}})
        opener = ok({})
        self.fetch(opener, blob)
        request = opener.requests[0][0]
        self.assertEqual(request.get_header("Authorization"), "Bearer " + TOKEN)
        self.assertEqual(request.get_header("Anthropic-beta"), "oauth-2025-04-20")
        self.assertEqual(opener.requests[0][1], 15)

    def test_expired_login_raises_login_expired(self):
        opener = ok({})
        blob = json.dumps({"claudeAiOauth": {"accessToken": TOKEN, "expiresAt": 1000}})
        with self.assertRaises(ai_usage.LoginExpired) as caught:
            self.fetch(opener, blob)
        self.assertEqual(str(caught.exception), "claude login expired")
        self.assertEqual(opener.requests, [])

    def test_unreadable_credentials_are_not_a_login_expiry(self):
        opener = ok({})
        self.assertEqual(self.message(opener, "{"), "claude credentials unreadable")
        blob = json.dumps({"claudeAiOauth": {"accessToken": "", "expiresAt": 1000}})
        self.assertEqual(self.message(opener, blob), "claude credentials unreadable")

    def test_login_that_has_not_expired_is_used(self):
        opener = ok({})
        blob = json.dumps({"claudeAiOauth": {"accessToken": TOKEN, "expiresAt": 99999999999999}})
        self.fetch(opener, blob)
        self.assertEqual(len(opener.requests), 1)

    def test_token_with_a_line_break_is_refused_before_any_request(self):
        for token in (TOKEN + "\nX", TOKEN + "\r", TOKEN + " X", TOKEN + "\u00e9"):
            with self.subTest(repr(token)):
                opener = ok({})
                blob = json.dumps({"claudeAiOauth": {"accessToken": token}})
                message = self.message(opener, blob)
                self.assertEqual(message, "claude credentials unreadable")
                self.assertNotIn(TOKEN, message)
                self.assertEqual(opener.requests, [])

    def test_value_error_from_the_transport_is_fixed_message(self):
        message = self.message(Opener(error=ValueError("Invalid header value " + TOKEN)))
        self.assertEqual(message, "claude usage endpoint unreachable")

    def test_plain_token_is_used_as_is(self):
        opener = ok({})
        self.fetch(opener, TOKEN)
        self.assertEqual(opener.requests[0][0].get_header("Authorization"), "Bearer " + TOKEN)

    def test_unreadable_credentials_blob_is_fixed_message(self):
        for blob in ('{"claudeAiOauth": {}}', "{not json", '{"other": 1}', '{"claudeAiOauth": {"accessToken": ""}}'):
            with self.subTest(blob):
                self.assertEqual(self.message(ok({}), blob), "claude credentials unreadable")

    def test_http_error_has_no_token(self):
        error = urllib.error.HTTPError("u", 401, "body " + TOKEN, {}, None)
        message = self.message(Opener(error=error))
        self.assertEqual(message, "claude usage endpoint returned HTTP 401")
        self.assertNotIn(TOKEN, message)

    def test_non_200_and_204_are_errors(self):
        self.assertEqual(self.message(Opener(Reply(204))), "claude usage endpoint returned HTTP 204")
        self.assertEqual(self.message(Opener(Reply(500, b"x"))), "claude usage endpoint returned HTTP 500")

    def test_transport_error_is_fixed_message(self):
        for error in (urllib.error.URLError("dns " + TOKEN), TimeoutError(), http.client.IncompleteRead(b"x")):
            with self.subTest(type(error).__name__):
                self.assertEqual(self.message(Opener(error=error)), "claude usage endpoint unreachable")
        read_error = Reply(200, read_error=http.client.IncompleteRead(b"abc"))
        self.assertEqual(self.message(Opener(read_error)), "claude usage endpoint unreachable")

    def test_unreadable_body_is_fixed_message(self):
        for body in (b"not json", b"[1, 2]", b"\xff\xfe", b'"text"'):
            with self.subTest(body):
                self.assertEqual(
                    self.message(Opener(Reply(200, body))), "claude usage endpoint returned an unreadable response"
                )

    def test_redirect_is_not_followed(self):
        hits = []

        class Second(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        second = http.server.HTTPServer(("127.0.0.1", 0), Second)

        class First(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:%d/x" % second.server_port)
                self.end_headers()

            def log_message(self, *args):
                pass

        first = http.server.HTTPServer(("127.0.0.1", 0), First)
        for server in (first, second):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with mock.patch.object(self.claude, "USAGE_URL", "http://127.0.0.1:%d/" % first.server_port):
                self.assertEqual(
                    self.message(None), "claude usage endpoint returned HTTP 302"
                )
        finally:
            first.shutdown()
            second.shutdown()
            first.server_close()
            second.server_close()
        self.assertEqual(hits, [])

    @unittest.skipUnless(os.environ.get("AI_USAGE_LIVE") == "1", "set AI_USAGE_LIVE=1")
    def test_live_claude_accounts(self):
        seen = 0
        for item in ("Claude Code-credentials", "Claude Code-credentials-66ec4f3e"):
            password, _ = ai_usage.lookup(item, 60)
            if password is None:
                continue
            seen += 1
            meters = self.claude.fetch({"secret": password})
            self.assertTrue(len(meters) >= 1, item)
        self.assertGreaterEqual(seen, 1)


if __name__ == "__main__":
    unittest.main()
