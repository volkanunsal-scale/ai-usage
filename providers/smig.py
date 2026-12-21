import json

from ai_usage import ChildTimeout, LoginExpired, run_child

LIMIT = 15
ARGV = ["smig", "quotas", "list", "--json", "--limit", "0"]


def version(token):
    return bool(token) and " " not in token and "0" <= token[0] <= "9"


def notice(line):
    head, found, tail = line.partition(" is available (you have ")
    if not found or not head.startswith("smig "):
        return False
    return version(head[5:]) and ")" in tail and version(tail.split(")", 1)[0])


def number(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result == result and abs(result) != float("inf") else None


def fetch(account):
    try:
        code, data = run_child(ARGV, LIMIT, merge_stderr=True)
    except ChildTimeout:
        raise RuntimeError("smig quotas timed out") from None
    except OSError:
        raise RuntimeError("smig binary not found") from None
    if code != 0:
        lines = data.decode("utf-8", errors="replace").split("\n")
        while lines and notice(lines[0]):
            lines.pop(0)
        if lines and lines[0].startswith("error (401):"):
            raise LoginExpired("smig login expired")
        raise RuntimeError("smig exited %d" % code)
    try:
        lines = data.decode("utf-8").split("\n")
        while lines and (not lines[0].strip() or notice(lines[0])):
            lines.pop(0)
        while lines and (not lines[-1].strip() or notice(lines[-1])):
            lines.pop()
        items = json.loads("\n".join(lines)).get("items")
    except (ValueError, AttributeError, RecursionError):
        items = None
    if not isinstance(items, list):
        raise RuntimeError("smig returned an unreadable budget list")
    identity = account.get("identity")
    budgets = [
        item
        for item in items
        if isinstance(item, dict)
        and item.get("type") == "budget"
        and item.get("status") == "approved"
        and (identity is None or item.get("identityName") == identity)
    ]
    if not budgets:
        raise RuntimeError("no approved SMIG budget found")
    if len(budgets) > 1:
        raise RuntimeError("several SMIG budgets; set identity in accounts.toml")
    item = budgets[0]
    limit = number(item.get("effectiveValue")) or number(item.get("value"))
    remaining = number(item.get("remaining"))
    if limit is None or limit <= 0 or remaining is None:
        raise RuntimeError("SMIG could not report the budget's spend")
    resets = item.get("resetAt")
    return [
        {
            "name": "budget",
            "used": round(max(0.0, limit - remaining), 2),
            "limit": limit,
            "unit": "usd",
            "resets_at": resets if isinstance(resets, str) and resets else None,
        }
    ]
