import http.client
import json
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:4000"
TIMEOUT = 15


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value == value and abs(value) != float("inf") else None


def fetch(account):
    request = urllib.request.Request(BASE + "/key/info", headers={"Accept": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            body = response.read(1 << 20)
    except urllib.error.HTTPError as error:
        raise RuntimeError("litellm returned HTTP %d" % error.code) from None
    except (OSError, http.client.HTTPException):
        raise RuntimeError("litellm forward did not answer") from None
    try:
        info = json.loads(body.decode("utf-8")).get("info")
    except (ValueError, AttributeError, RecursionError):
        info = None
    spend = number(info.get("spend")) if isinstance(info, dict) else None
    if spend is None:
        raise RuntimeError("litellm returned an unreadable response")
    raw_limit = info.get("max_budget")
    limit = number(raw_limit)
    if raw_limit is not None and limit is None:
        raise RuntimeError("litellm returned an unreadable response")
    resets = info.get("budget_reset_at")
    return [
        {
            "name": "spend",
            "used": round(spend, 2),
            "limit": limit,
            "unit": "usd",
            "resets_at": resets if isinstance(resets, str) and resets else None,
        }
    ]
