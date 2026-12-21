from ai_usage import ChildTimeout, run_child

LIMIT = 15
KNOWN = ("Error: no quota summary is available for this account",)


def fetch(account):
    try:
        code, data = run_child(["agy", "usage"], LIMIT, merge_stderr=True)
    except ChildTimeout:
        raise RuntimeError("agy usage timed out") from None
    except OSError:
        raise RuntimeError("agy binary not found") from None
    if code == 0:
        raise RuntimeError("unrecognized agy usage output")
    text = data.decode("utf-8", errors="replace")
    if not text:
        raise RuntimeError("agy exited %d with no output" % code)
    first = text.splitlines()[0]
    if not first.strip():
        raise RuntimeError("agy exited %d with a blank first line" % code)
    if first.strip() in KNOWN:
        raise RuntimeError(first.strip())
    raise RuntimeError("agy exited %d with an unrecognized message" % code)
