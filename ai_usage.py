#!/usr/bin/env python3
import argparse
import copy
import datetime
import fcntl
import fractions
import getpass
import importlib.util
import json
import math
import os
import re
import select
import selectors
import signal
import stat
import subprocess
import sys
import threading
import time
import tomllib

INVALID_METER = "invalid meter from provider"
REFRESH_GRACE = 5.0
MAX_ANSWER = 1 << 20
UNITS = ("percent", "usd", "tokens")


class AccountsError(Exception):
    pass


class ChildTimeout(Exception):
    def __init__(self, partial=b""):
        super().__init__("child timed out")
        self.partial = partial


class LoginExpired(Exception):
    pass


HOLDER = (
    "import os, select, signal, sys\n"
    "kq = select.kqueue()\n"
    "event = select.kevent(int(sys.argv[1]), select.KQ_FILTER_PROC,"
    " select.KQ_EV_ADD | select.KQ_EV_ONESHOT, select.KQ_NOTE_EXIT)\n"
    "try:\n"
    "    got = kq.control([event], 1, 0)\n"
    "except OSError:\n"
    "    sys.exit(1)\n"
    "if any(r.flags & select.KQ_EV_ERROR for r in got):\n"
    "    sys.exit(1)\n"
    "os.write(1, b'R')\n"
    "if not got:\n"
    "    kq.control(None, 1, None)\n"
    "os.killpg(0, signal.SIGKILL)\n"
)

_lock = threading.Lock()
_cond = threading.Condition(_lock)
_children = []
_state = {"closing": False, "launching": 0}
_group_lock = threading.Lock()
_group = {"holder": None, "killed": False}


def load_accounts(path):
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except FileNotFoundError:
        return {}
    except OSError:
        raise AccountsError("cannot read the file") from None
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise AccountsError("the file is not valid UTF-8") from None
    except tomllib.TOMLDecodeError as error:
        raise AccountsError(str(error)) from None
    accounts = data.get("accounts", {})
    if not isinstance(accounts, dict):
        raise AccountsError("accounts must be a table")
    for table in accounts.values():
        if not isinstance(table, dict):
            raise AccountsError("an account entry must be a table")
        if "secret" in table and (not isinstance(table["secret"], str) or not table["secret"]):
            raise AccountsError("secret must be a non-empty string")
        if "login" in table and not valid_login(table["login"]):
            raise AccountsError("login must be a non-empty list of non-empty strings")
        if "login_auto" in table and not (isinstance(table["login_auto"], bool) or table["login_auto"] == "ask"):
            raise AccountsError('login_auto must be true, false or "ask"')
    return accounts


def valid_login(value):
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(item, str) and item and "\x00" not in item for item in value)
    )


def kill_holder(holder):
    try:
        holder.kill()
    except OSError:
        pass
    try:
        holder.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass


def private_group():
    with _group_lock:
        if _group["holder"] is not None:
            return _group["holder"].pid
        if not hasattr(select, "kqueue"):
            raise OSError("no kqueue")
        holder = subprocess.Popen(
            [sys.executable, "-I", "-c", HOLDER, str(os.getpid())],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            process_group=0,
        )
        _group["holder"] = holder
        acknowledged = False
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(holder.stdout, selectors.EVENT_READ)
                if selector.select(2):
                    acknowledged = os.read(holder.stdout.fileno(), 1) == b"R"
        except (OSError, ValueError):
            acknowledged = False
        finally:
            try:
                holder.stdout.close()
            except OSError:
                pass
        if not acknowledged:
            kill_holder(holder)
            _group["holder"] = None
            raise OSError("cannot start a process group")
        return holder.pid


def kill_group(deadline=None):
    if deadline is None:
        deadline = time.monotonic() + 0.5
    holder = _group["holder"]
    if holder is None or _group["killed"]:
        return
    try:
        os.killpg(holder.pid, signal.SIGKILL)
    except OSError:
        return
    _group["killed"] = True
    try:
        holder.wait(timeout=max(0.0, min(1.0, deadline - time.monotonic())))
    except subprocess.TimeoutExpired:
        pass


def run_child(argv, timeout, merge_stderr=False, bounded=None):
    if bounded is not None and bounded[0] - bounded[1]() <= 0:
        raise ChildTimeout(b"")
    with _lock:
        if _state["closing"]:
            raise ChildTimeout(b"")
        _state["launching"] += 1
    proc = None
    try:
        try:
            gid = private_group()
        except OSError:
            raise ChildTimeout(b"") from None
        if bounded is not None:
            out_target = err_target = subprocess.DEVNULL
        else:
            out_target = subprocess.PIPE
            err_target = subprocess.STDOUT if merge_stderr else subprocess.DEVNULL
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=out_target,
            stderr=err_target,
            process_group=gid,
        )
    finally:
        with _lock:
            if proc is not None:
                _children.append(proc)
            _state["launching"] -= 1
            _cond.notify_all()
            refused = _state["closing"]
    if refused:
        proc.kill()
        if proc.stdout is not None:
            proc.stdout.close()
        raise ChildTimeout(b"")
    try:
        if bounded is not None:
            proc.wait(timeout=max(0.0, bounded[0] - bounded[1]()))
            out = None
        else:
            out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as first:
        proc.kill()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        if bounded is not None:
            raise ChildTimeout(b"") from None
        recovered = None
        try:
            recovered, _ = proc.communicate(timeout=0.5)
        except subprocess.TimeoutExpired as second:
            recovered = second.stdout
        try:
            proc.stdout.close()
        except OSError:
            pass
        raise ChildTimeout(recovered or first.stdout or b"") from None
    return proc.returncode, out


def kill_children():
    with _lock:
        children = list(_children)
    for proc in children:
        try:
            proc.kill()
        except OSError:
            pass


def reap_children():
    start = time.monotonic()
    with _lock:
        _state["closing"] = True
        children = list(_children)
    for proc in children:
        try:
            proc.kill()
        except OSError:
            pass
    with _cond:
        _cond.wait_for(lambda: _state["launching"] == 0, timeout=0.5)
        children = list(_children)
    for proc in children:
        try:
            proc.kill()
        except OSError:
            pass
    end = max(start + 1.0, time.monotonic() + 0.5)
    for proc in children:
        try:
            proc.wait(timeout=max(0.0, end - time.monotonic()))
        except (subprocess.TimeoutExpired, OSError):
            pass
    kill_group(end)


def lookup(item, timeout):
    user = os.environ.get("USER") or getpass.getuser()
    try:
        code, data = run_child(["security", "find-generic-password", "-a", user, "-s", item, "-w"], timeout)
    except OSError:
        return None, ""
    text = data.decode("utf-8", errors="replace").strip()
    if code != 0:
        return None, text
    try:
        password = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None, text
    return (password or None), text


def with_secret(table, password):
    result = copy.deepcopy(table)
    result["secret"] = password
    return result


def redact(text, secrets):
    spans = []
    for secret in secrets:
        if not secret:
            continue
        index = text.find(secret)
        while index != -1:
            spans.append((index, index + len(secret)))
            index = text.find(secret, index + 1)
    spans.sort()
    merged = []
    for begin, end in spans:
        if merged and begin <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([begin, end])
    out = []
    position = 0
    for begin, end in merged:
        out.append(text[position:begin])
        out.append("***")
        position = end
    out.append(text[position:])
    return "".join(out)


def scrub_entry(entry, secrets):
    secrets = [s for s in secrets if s]
    result = dict(entry)
    if not secrets:
        return result
    if not entry.get("ok"):
        if "error" in result:
            result["error"] = redact(str(result["error"]), secrets).split("\n")[0]
        return result
    for meter in entry.get("meters", []):
        for key in ("name", "unit", "resets_at"):
            value = meter.get(key)
            if isinstance(value, str) and any(s in value for s in secrets):
                blocked = {"ok": False, "error": "provider output contained a secret"}
                if "spec" in entry:
                    blocked = {"spec": entry["spec"], **blocked}
                return blocked
    return result


def login_suffix(spec):
    return "; run: ai-usage login " + spec


def finish_entry(entry, secrets, suffix):
    result = scrub_entry(entry, secrets)
    if not result.get("ok") and "error" in result:
        result["error"] = str(result["error"]).split("\n")[0] + suffix
    return result


def valid_spec(spec):
    return re.fullmatch(r"[a-z][a-z0-9-]*:[A-Za-z0-9._-]+", spec) is not None


def default_providers_dir(script_path):
    return os.path.join(os.path.dirname(os.path.realpath(script_path)), "providers")


def find_provider(providers_dir, name):
    path = os.path.join(providers_dir, name + ".py")
    return path if os.path.isfile(path) else None


def is_number(value):
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value)


def normalize_meters(raw):
    if not isinstance(raw, list):
        raise ValueError(INVALID_METER)
    meters = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError(INVALID_METER)
        name = item.get("name")
        used = item.get("used")
        unit = item.get("unit")
        limit = item.get("limit")
        resets_at = item.get("resets_at")
        if not isinstance(name, str) or not name:
            raise ValueError(INVALID_METER)
        if not is_number(used) or unit not in UNITS:
            raise ValueError(INVALID_METER)
        if limit is not None and (not is_number(limit) or limit < 0):
            raise ValueError(INVALID_METER)
        if unit == "percent" and limit != 100:
            raise ValueError(INVALID_METER)
        if resets_at is not None:
            if not isinstance(resets_at, str):
                raise ValueError(INVALID_METER)
            try:
                datetime.datetime.fromisoformat(resets_at)
            except ValueError:
                raise ValueError(INVALID_METER) from None
        if limit is None or limit == 0:
            left = None
        elif used >= limit:
            left = 0
        elif used <= 0:
            left = 100
        else:
            left = int((1 - fractions.Fraction(used) / fractions.Fraction(limit)) * 100 + fractions.Fraction(1, 2))
        meters.append(
            {"name": name, "used": used, "limit": limit, "unit": unit, "resets_at": resets_at, "left_percent": left}
        )
    try:
        json.dumps(meters, allow_nan=False)
    except ValueError:
        raise ValueError(INVALID_METER) from None
    return meters


def load_provider(path):
    name = "ai_usage_provider_" + os.path.splitext(os.path.basename(path))[0]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def isolate_output():
    saved = os.dup(1)
    null = os.open(os.devnull, os.O_RDWR)
    os.dup2(null, 1)
    os.dup2(null, 2)
    os.close(null)
    return saved


def accept_result(slot, deadline):
    if slot is None:
        return None
    return slot[0] if slot[1] <= deadline else None


def decode_text(data):
    return data.decode("utf-8", errors="replace").strip()


def shown(error):
    text = str(error)
    return text if text.split("\n")[0] else type(error).__name__


def run_specs(specs, accounts, providers_dir, timeout, clock=time.monotonic, info=None, hooks=True):
    start = clock()
    deadline = start + timeout
    count = len(specs)
    entries = [None] * count
    origin = [None] * count
    slots = [None] * count
    started = [False] * count
    waiting = {}
    lookups = {}
    refreshes = {}
    hook_boxes = {}
    asked = set()
    pending = {}
    retried = set()
    suffixes = {}
    paths = [None] * count
    secrets = []

    def remaining():
        return deadline - clock()

    def set_entry(i, entry, source="coordinator"):
        entries[i] = entry
        origin[i] = source

    def fail(i, text):
        set_entry(i, {"spec": specs[i], "ok": False, "error": text})

    def add_secret(text):
        if text and text not in secrets:
            secrets.append(text)

    def start_provider(i, path, table):
        spec = specs[i]

        def body():
            expired = False
            try:
                module = load_provider(path)
                fetch = getattr(module, "fetch", None)
                if fetch is None:
                    entry = {"spec": spec, "ok": False, "error": "provider has no fetch"}
                else:
                    entry = {"spec": spec, "ok": True, "meters": normalize_meters(fetch(table))}
            except LoginExpired as error:
                expired = True
                entry = {"spec": spec, "ok": False, "error": shown(error)}
            except BaseException as error:
                entry = {"spec": spec, "ok": False, "error": shown(error)}
            slots[i] = (entry, clock(), expired)

        thread = threading.Thread(target=body, daemon=True)
        try:
            thread.start()
        except RuntimeError:
            fail(i, "could not start thread")
            return
        started[i] = True

    def start_hook(spec, argv):
        box = {"event": threading.Event(), "outcome": False}

        def body():
            try:
                code, _ = run_child(argv, 0, bounded=(deadline, clock))
                box["outcome"] = code == 0 and clock() <= deadline
            except Exception:
                box["outcome"] = False
            finally:
                box["event"].set()

        hook_boxes[spec] = box
        try:
            threading.Thread(target=body, daemon=True).start()
        except RuntimeError:
            box["event"].set()

    def login_hint(i):
        return login_suffix(specs[i])

    def start_lookup(item, limit):
        box = {"event": threading.Event(), "outcome": None}

        def body():
            try:
                box["outcome"] = lookup(item, limit)
            except ChildTimeout as error:
                box["outcome"] = error
            except Exception:
                box["outcome"] = ChildTimeout(b"")
            finally:
                box["event"].set()

        box["thread"] = threading.Thread(target=body, daemon=True)
        box["thread"].start()
        return box

    def register(box):
        if box.get("registered") or not box["event"].is_set():
            return
        box["registered"] = True
        outcome = box["outcome"]
        if isinstance(outcome, ChildTimeout):
            add_secret(decode_text(outcome.partial))
        else:
            password, text = outcome
            add_secret(text)
            if password is not None:
                add_secret(password)

    for i, spec in enumerate(specs):
        name = spec.partition(":")[0]
        path = find_provider(providers_dir, name)
        if path is None:
            fail(i, "unknown provider: " + name)
            continue
        if spec not in accounts:
            fail(i, "unknown account: " + spec)
            continue
        room = remaining()
        if room <= 0:
            fail(i, "timeout")
            continue
        paths[i] = path
        table = accounts[spec]
        if "secret" in table:
            item = table["secret"]
            if item not in lookups:
                try:
                    lookups[item] = start_lookup(item, min(5.0, room))
                except RuntimeError:
                    fail(i, "could not start thread")
                    continue
            waiting[i] = (lookups[item], item)
        else:
            start_provider(i, path, copy.deepcopy(table))

    def undecided():
        return [i for i in range(count) if entries[i] is None]

    def retry(i):
        spec = specs[i]
        table = accounts[spec]
        retried.add(i)
        if "secret" not in table:
            start_provider(i, paths[i], copy.deepcopy(table))
            return
        if spec not in refreshes:
            try:
                refreshes[spec] = start_lookup(table["secret"], min(5.0, remaining()))
            except RuntimeError:
                fail(i, "could not start thread")
                return
        waiting[i] = (refreshes[spec], table["secret"])

    def collect(final=False):
        for i in range(count):
            if entries[i] is not None or not started[i]:
                continue
            accepted = accept_result(slots[i], deadline)
            if accepted is None:
                continue
            table = accounts[specs[i]]
            if not slots[i][2] or "login" not in table:
                set_entry(i, accepted, "provider")
            elif i in retried or final or not hooks or table.get("login_auto") is False or table.get("login_auto") == "ask":
                set_entry(i, accepted, "provider")
                suffixes[i] = login_hint(i)
                if table.get("login_auto") == "ask":
                    asked.add(i)
            else:
                slots[i] = None
                started[i] = False
                pending[i] = accepted
                if specs[i] not in hook_boxes:
                    start_hook(specs[i], table["login"])

    while undecided():
        if remaining() <= 0:
            break
        for i in list(pending):
            box = hook_boxes[specs[i]]
            if not box["event"].is_set():
                continue
            entry = pending.pop(i)
            if not box["outcome"]:
                set_entry(i, entry, "provider")
                suffixes[i] = login_hint(i)
            elif remaining() > 0:
                retry(i)
            else:
                fail(i, "timeout")
        for i in list(waiting):
            box, item = waiting[i]
            if not box["event"].is_set():
                continue
            del waiting[i]
            register(box)
            outcome = box["outcome"]
            if isinstance(outcome, ChildTimeout):
                fail(i, "keychain lookup timed out: " + item)
            elif outcome[0] is None:
                fail(i, "no keychain item: " + item)
            elif remaining() > 0:
                start_provider(i, paths[i], with_secret(accounts[specs[i]], outcome[0]))
            else:
                fail(i, "timeout")
        collect()
        if not undecided():
            break
        pause = remaining()
        if pause <= 0:
            break
        time.sleep(min(0.02, pause))

    collect(final=True)
    kill_children()
    grace_end = time.monotonic() + 1.0
    boxes = [*lookups.values(), *refreshes.values()]
    for box in boxes:
        box["thread"].join(max(0.0, grace_end - time.monotonic()))
    for box in hook_boxes.values():
        box["event"].wait(max(0.0, grace_end - time.monotonic()))
    unfinished = False
    for box in boxes:
        if box["event"].is_set():
            register(box)
        else:
            unfinished = True
    for i in list(pending):
        box = hook_boxes[specs[i]]
        if not (box["event"].is_set() and box["outcome"]):
            set_entry(i, pending.pop(i), "provider")
            suffixes[i] = login_hint(i)
    for i in undecided():
        fail(i, "timeout")
    if unfinished:
        for i in range(count):
            if origin[i] == "provider":
                fail(i, "output withheld: a keychain lookup did not finish")
    applied = [suffixes[i] if i in suffixes and origin[i] == "provider" else "" for i in range(count)]
    if info is not None:
        info["asks"] = [specs[i] for i in sorted(asked) if origin[i] == "provider"]
        info["secrets"] = list(secrets)
        info["raw"] = [{"entry": dict(entries[i]), "suffix": applied[i]} for i in range(count)]
    return [finish_entry(entry, secrets, applied[i]) for i, entry in enumerate(entries)]


BAR_WIDTH = 20
LEFT_WIDTH = 9
GAUGE_WIDTH = BAR_WIDTH + 1 + LEFT_WIDTH
STYLES = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33"}


def plain(text):
    return "".join(char if char.isprintable() else "?" for char in text)


def grouped(value, places):
    if isinstance(value, int):
        return format(value, ",") + ("." + "0" * places if places else "")
    return format(value, ",.%df" % places)


def amount(value, unit):
    if unit == "percent":
        return (str(value) if isinstance(value, int) else "%g" % value) + "%"
    if unit == "usd":
        return "$" + grouped(value, 2)
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return grouped(value, 0 if isinstance(value, int) else 2)


def paint(text, style, color):
    if not color or not text:
        return text
    return "\x1b[" + STYLES[style] + "m" + text + "\x1b[0m"


def level(left):
    if left >= 50:
        return "green"
    if left >= 20:
        return "yellow"
    return "red"


def bar(left):
    filled = int(left * BAR_WIDTH / 100 + 0.5)
    return "\u2588" * filled + "\u2591" * (BAR_WIDTH - filled)


def resets_label(value, now):
    try:
        when = datetime.datetime.fromisoformat(value)
    except ValueError:
        return "resets " + plain(value)
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    seconds = (when - now).total_seconds()
    if seconds <= 0:
        return "resets now"
    days, rest = divmod(int(seconds // 60), 1440)
    hours, minutes = divmod(rest, 60)
    if days:
        return "resets in %dd %dh" % (days, hours)
    if hours:
        return "resets in %dh %dm" % (hours, minutes)
    return "resets in %dm" % max(minutes, 1)


def meter_cells(item, now):
    unit = item["unit"]
    used = amount(item["used"], unit)
    if unit == "percent":
        text = used + " used"
    elif item["limit"] is None:
        text = used
    else:
        text = used + " of " + amount(item["limit"], unit)
    reset = resets_label(item["resets_at"], now) if item["resets_at"] else ""
    return plain(item["name"]), item["left_percent"], text, reset


def gauge(left, color):
    if left is None:
        return paint("no limit", "dim", color) + " " * (GAUGE_WIDTH - len("no limit"))
    label = ("%d%% left" % left).rjust(LEFT_WIDTH)
    return paint(bar(left), level(left), color) + " " + paint(label, level(left), color)


def format_text(results, color=False, now=None):
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    shown = [[meter_cells(item, now) for item in entry["meters"]] if entry["ok"] else [] for entry in results]
    name_width = max((len(cells[0]) for group in shown for cells in group), default=0)
    text_width = max((len(cells[2]) for group in shown for cells in group), default=0)
    blocks = []
    for entry, group in zip(results, shown):
        lines = [paint(plain(entry["spec"]), "bold", color)]
        if not entry["ok"]:
            lines.append("  " + paint("\u2717 " + plain(entry["error"]), "red", color))
        elif not group:
            lines.append("  " + paint("\u2013 no meters", "dim", color))
        for name, left, text, reset in group:
            parts = ["  " + name.ljust(name_width), gauge(left, color), text.ljust(text_width)]
            if reset:
                parts.append(paint(reset, "dim", color))
            lines.append("  ".join(parts).rstrip())
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n"


def render(results, fmt, color=False, now=None):
    if fmt == "json":
        return json.dumps({"results": results}, indent=2, allow_nan=False) + "\n"
    if fmt == "text":
        return format_text(results, color, now)
    raise ValueError(fmt)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="ai-usage",
        description="Print usage meters for provider:account specs, or for every account in the accounts file when none is given, as a text table or JSON.",
        allow_abbrev=False,
    )
    parser.add_argument("--accounts", default="~/.config/ai-usage/accounts.toml")
    parser.add_argument("--providers", default=None)
    parser.add_argument("--timeout", type=float, default=20.0)
    parser.add_argument("--format", choices=("json", "text"), default="text")
    parser.add_argument("--color", choices=("auto", "always", "never"), default="auto")
    parser.add_argument("--fetch-fd", type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument("specs", nargs="*", metavar="SPEC")
    return parser


def write_all(descriptor, data):
    view = memoryview(data)
    while view:
        view = view[os.write(descriptor, view):]


def fetch_fd_refused(args):
    try:
        if args.fetch_fd < 3:
            return True
        if not stat.S_ISFIFO(os.fstat(args.fetch_fd).st_mode):
            return True
        if fcntl.fcntl(args.fetch_fd, fcntl.F_GETFL) & os.O_ACCMODE != os.O_WRONLY:
            return True
        if any(stat.S_ISFIFO(os.fstat(number).st_mode) for number in (0, 1, 2)):
            return True
    except (OSError, OverflowError):
        return True
    return not (len(args.specs) == 1 and valid_spec(args.specs[0]))


def in_foreground():
    try:
        return os.tcgetpgrp(0) == os.getpgrp()
    except OSError:
        return True


def refresh_argv(args, path):
    options = []
    for key, value in sys._xoptions.items():
        options += ["-X", key if value is True else "%s=%s" % (key, value)]
    argv = [
        sys.executable,
        *subprocess._args_from_interpreter_flags(),
        *options,
        os.path.realpath(__file__),
        "--accounts=" + path,
        "--timeout=" + str(args.timeout),
    ]
    if args.providers:
        argv.append("--providers=" + args.providers)
    return argv


def read_answer(fd, deadline):
    chunks = []
    size = 0
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            wait = deadline - time.monotonic()
            if wait <= 0:
                return None
            if not selector.select(min(wait, 1.0)):
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
            size += len(chunk)
            if size > MAX_ANSWER:
                return None


def checked_answer(spec, data):
    try:
        answer = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(answer, dict) or set(answer) != {"entry", "hinted", "secrets"}:
        return None
    entry, hinted, secrets = answer["entry"], answer["hinted"], answer["secrets"]
    if not isinstance(hinted, bool) or not isinstance(secrets, list):
        return None
    if not all(isinstance(item, str) for item in secrets):
        return None
    if not isinstance(entry, dict) or entry.get("spec") != spec or not isinstance(entry.get("ok"), bool):
        return None
    if entry["ok"]:
        try:
            clean = {"spec": spec, "ok": True, "meters": normalize_meters(entry.get("meters"))}
        except (ValueError, TypeError, RecursionError):
            return None
    elif isinstance(entry.get("error"), str):
        clean = {"spec": spec, "ok": False, "error": entry["error"]}
    else:
        return None
    return clean, hinted, secrets


def fetch_again(spec, argv_base, timeout):
    r, w = os.pipe()
    proc = None
    try:
        deadline = time.monotonic() + timeout + REFRESH_GRACE
        proc = subprocess.Popen(
            [*argv_base, "--fetch-fd=" + str(w), spec],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=(w,),
        )
        os.close(w)
        w = None
        data = read_answer(r, deadline)
        if data is None:
            return None
        code = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        return data if code == 0 else None
    finally:
        os.close(r)
        if w is not None:
            os.close(w)
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()


def offer_logins(info, accounts, out_fd, argv_base, color, timeout):
    asked = set()
    for spec in info["asks"]:
        if spec in asked:
            continue
        asked.add(spec)
        failure = "cannot ask about " + spec
        try:
            write_all(out_fd, ("Log in to %s now? [y/N] " % spec).encode("utf-8"))
            line = sys.stdin.readline()
            if line == "":
                write_all(out_fd, b"\n")
                break
            if line.strip().lower() not in ("y", "yes"):
                continue
            failure = "cannot start the login hook for " + spec
            if subprocess.run(accounts[spec]["login"], stdout=out_fd, stderr=out_fd).returncode != 0:
                continue
            failure = "cannot read %s again" % spec
            data = fetch_again(spec, argv_base, timeout)
            answer = None if data is None else checked_answer(spec, data)
            if answer is None:
                write_all(out_fd, ("ai-usage: " + failure + "\n").encode("utf-8"))
                continue
            entry, hinted, secrets = answer
            info["secrets"].extend(secrets)
            done = finish_entry(entry, info["secrets"], login_suffix(spec) if hinted else "")
            write_all(out_fd, format_text([done], color).encode("utf-8"))
        except (OSError, ValueError, UnicodeError, subprocess.TimeoutExpired):
            try:
                write_all(out_fd, ("ai-usage: " + failure + "\n").encode("utf-8"))
            except OSError:
                pass


def login_command(specs, accounts):
    if len(specs) != 1:
        print("ai-usage: login takes exactly one provider:account spec", file=sys.stderr)
        return 2
    spec = specs[0]
    if not valid_spec(spec):
        print("ai-usage: not a provider:account spec", file=sys.stderr)
        return 2
    if spec not in accounts:
        print("ai-usage: unknown account: " + spec, file=sys.stderr)
        return 2
    if "login" not in accounts[spec]:
        print("ai-usage: %s has no login hook" % spec, file=sys.stderr)
        return 2
    try:
        code = subprocess.run(accounts[spec]["login"]).returncode
    except OSError:
        print("ai-usage: cannot start the login hook for " + spec, file=sys.stderr)
        return 1
    return 128 - code if code < 0 else code


def main(argv=None, isolate=False):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not (args.timeout > 0 and math.isfinite(args.timeout)):
        parser.error("--timeout must be a number above 0")
    if args.fetch_fd is not None and fetch_fd_refused(args):
        print("ai-usage: --fetch-fd needs a write-only pipe the caller opened and one provider:account spec", file=sys.stderr)
        return 2
    login = args.specs[:1] == ["login"]
    if not login:
        for spec in args.specs:
            if not valid_spec(spec):
                parser.error("not a provider:account spec")
    path = os.path.expanduser(args.accounts)
    try:
        accounts = load_accounts(path)
    except AccountsError as error:
        print("ai-usage: accounts file %s: %s" % (path, error), file=sys.stderr)
        return 2
    if login:
        return login_command(args.specs[1:], accounts)
    specs = args.specs
    if not specs:
        specs = list(accounts)
        if not specs:
            print("ai-usage: no accounts in %s" % path, file=sys.stderr)
            return 2
        for spec in specs:
            if not valid_spec(spec):
                print("ai-usage: accounts file %s: not a provider:account spec: %r" % (path, spec), file=sys.stderr)
                return 2
    providers_dir = args.providers or default_providers_dir(__file__)
    try:
        private_group()
    except OSError:
        print("ai-usage: cannot start a process group", file=sys.stderr)
        return 1
    color = args.color == "always" or (
        args.color == "auto" and os.isatty(1) and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"
    )
    fetching = args.fetch_fd is not None
    if fetching:
        os.set_inheritable(args.fetch_fd, False)
    terminal = os.isatty(0) and os.isatty(1) and in_foreground()
    descriptor = isolate_output() if isolate else None
    info = {}
    try:
        results = run_specs(specs, accounts, providers_dir, args.timeout, info=info, hooks=not fetching)
    finally:
        reap_children()
    if fetching:
        raw = info["raw"][0]
        reply = {"entry": raw["entry"], "hinted": bool(raw["suffix"]), "secrets": info["secrets"]}
        try:
            write_all(args.fetch_fd, json.dumps(reply).encode("utf-8"))
            os.close(args.fetch_fd)
        except OSError:
            return 1
        return 0
    data = render(results, args.format, color).encode("utf-8")
    try:
        if descriptor is not None:
            write_all(descriptor, data)
        else:
            sys.stdout.write(data.decode("utf-8"))
            sys.stdout.flush()
    except OSError:
        return 1
    if info["asks"] and args.format == "text" and descriptor is not None and terminal:
        offer_logins(info, accounts, descriptor, refresh_argv(args, path), color, args.timeout)
    return 0


def exit_code(error):
    if error.code is None:
        return 0
    return error.code if isinstance(error.code, int) else 1


if __name__ == "__main__":
    sys.modules.setdefault("ai_usage", sys.modules[__name__])

    def on_term(signum, frame):
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, on_term)
    code = 1
    try:
        code = main(isolate=True)
    except KeyboardInterrupt:
        code = 130
    except SystemExit as error:
        code = exit_code(error)
    finally:
        kill_group()
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except (OSError, ValueError):
            pass
        os._exit(code)
