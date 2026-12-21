import http.client
import json
import math
import time
import urllib.error
import urllib.request

from ai_usage import LoginExpired

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
DEFAULT_DECIMALS = 2
NAMES = {
    "five_hour": "5-hour",
    "seven_day": "weekly",
    "seven_day_opus": "weekly opus",
    "seven_day_sonnet": "weekly sonnet",
}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def bearer(secret):
    text = secret.strip()
    if not text.startswith("{"):
        return text
    try:
        login = json.loads(text)["claudeAiOauth"]
        token = login["accessToken"]
        expires = login.get("expiresAt")
    except (ValueError, KeyError, TypeError, AttributeError):
        raise RuntimeError("claude credentials unreadable") from None
    if not isinstance(token, str) or not token:
        raise RuntimeError("claude credentials unreadable")
    if number(expires) is not None and expires / 1000 < time.time():
        raise LoginExpired("claude login expired")
    return token


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def window_meters(data):
    meters = []
    for key, value in data.items():
        if key == "extra_usage" or not isinstance(value, dict):
            continue
        used = number(value.get("utilization"))
        if used is None:
            continue
        resets = value.get("resets_at")
        meters.append(
            {
                "name": NAMES.get(key, key.replace("_", " ")),
                "used": used,
                "limit": 100,
                "unit": "percent",
                "resets_at": resets if isinstance(resets, str) else None,
            }
        )
    return meters


def extra_usage_meter(data):
    extra = data.get("extra_usage")
    if not isinstance(extra, dict) or extra.get("is_enabled") is not True:
        return None
    used = number(extra.get("used_credits"))
    limit = number(extra.get("monthly_limit"))
    if used is None or limit is None:
        return None
    places = extra.get("decimal_places")
    if isinstance(places, bool) or not isinstance(places, int) or not 0 <= places <= 6:
        places = DEFAULT_DECIMALS
    divisor = 10**places
    return {"name": "extra usage", "used": used / divisor, "limit": limit / divisor, "unit": "usd", "resets_at": None}


def fetch(account, _open=None):
    token = bearer(account["secret"])
    if not token.isascii() or not token.isprintable() or " " in token:
        raise RuntimeError("claude credentials unreadable")
    request = urllib.request.Request(
        USAGE_URL,
        headers={"Authorization": "Bearer " + token, "anthropic-beta": "oauth-2025-04-20", "Accept": "application/json"},
    )
    opener = _open or urllib.request.build_opener(NoRedirect).open
    try:
        with opener(request, timeout=15) as response:
            status = response.status
            body = response.read() if status == 200 else b""
    except urllib.error.HTTPError as error:
        raise RuntimeError("claude usage endpoint returned HTTP %d" % error.code) from None
    except (OSError, ValueError, http.client.HTTPException):
        raise RuntimeError("claude usage endpoint unreachable") from None
    if status != 200:
        raise RuntimeError("claude usage endpoint returned HTTP %d" % status)
    try:
        data = json.loads(body.decode("utf-8"))
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise RuntimeError("claude usage endpoint returned an unreadable response")
    meters = window_meters(data)
    extra = extra_usage_meter(data)
    if extra is not None:
        meters.append(extra)
    return meters
