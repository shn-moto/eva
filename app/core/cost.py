"""What Eva costs: every Claude call (every round of a tool loop too) priced from
its usage, totals per day on disk, and a daily limit - after it she says so
once and stays off Claude until midnight (Иван, 2026-11-20: $5.6 in a day,
the cache was missing; see core/llm.py _params).

Prices per million tokens (claude-api skill, 2026-12): cache writes 1.25x the
input price for the 5-minute TTL, 2x for the 1-hour one; reads as listed."""
import contextlib
import json
import os
import threading
import time

from core.util import log
from core import profile

SPEND_FILE = "/var/lib/eva/spend.json"
DAILY_LIMIT = profile.tune("cost.daily_limit", 3.0)      # USD a day
PRICES = {   # model: (input, output, cache read)
    "claude-sonnet-5-6": (2.0, 10.0, 0.10),
    "claude-opus-5-6": (4.0, 20.0, 0.20),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10),
    "claude-opus-5-5": (4.0, 20.0, 0.20),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}
WEB_SEARCH_USD = 0.01
_lock = threading.Lock()


# The admin page's switch «Платный API» (services/admin, /api/paid): off - no Claude call at all, no
# cache warm; the router's local commands go on. Asked for while testing: a bug must not burn money
# (2026-11-27, $1.21 on a day without one clever question).
PAID_FILE = os.environ.get("EVA_PAID", "/var/lib/eva/paid.json")
_paid = {"mtime": None, "on": True}


def paid_on():
    try:
        m = os.path.getmtime(PAID_FILE)
    except OSError:
        return True
    if m != _paid["mtime"]:
        try:
            with open(PAID_FILE, encoding="utf-8") as f:
                _paid["on"] = json.load(f).get("on", True) is not False
        except (OSError, ValueError):
            _paid["on"] = True
        _paid["mtime"] = m
    return _paid["on"]


def set_paid(on, by=None):
    """The same switch from her side: «Ева, пожалуйста, будь умничкой» / «Ева, отдыхай» (dialog.py, user, todo 4,
    2026-12-04). The admin page's format, so its checkbox shows the state."""
    import datetime
    rec = {"on": bool(on), "at": datetime.datetime.now().astimezone().isoformat(timespec="seconds")}
    if by:
        rec["by"] = by
    tmp = PAID_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False)
    os.replace(tmp, PAID_FILE)
    log(f"paid API switched {'on' if on else 'off'}" + (f" by {by}" if by else ""))


# One turn past the switch: «@# …» in Telegram, «Ева, будь умницей, …» aloud (user, 2026-11-29). Of this thread only,
# so nothing else slips through meanwhile; the daily limit still holds.
_forced = threading.local()


@contextlib.contextmanager
def forced(on=True):
    was, _forced.on = getattr(_forced, "on", False), bool(on)
    try:
        yield
    finally:
        _forced.on = was


class OverBudget(Exception):
    """Today's limit is spent."""


def _today():
    return time.strftime("%Y-%m-%d")


def _load():
    try:
        return json.load(open(SPEND_FILE, encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(d):
    tmp = SPEND_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, SPEND_FILE)
    except OSError as e:
        log("spend save error:", e)


def price(model, usage):
    """USD of one call from its usage."""
    pin, pout, pread = PRICES.get(model, PRICES["claude-opus-5-6"])
    cc = getattr(usage, "cache_creation", None)
    w1h = getattr(cc, "ephemeral_1h_input_tokens", 0) or 0 if cc else 0
    w5m = getattr(cc, "ephemeral_5m_input_tokens", 0) or 0 if cc else 0
    written = usage.cache_creation_input_tokens or 0
    if not (w1h or w5m):
        w5m = written                          # no breakdown: the cheaper TTL
    tokens = ((usage.input_tokens or 0) * pin + (usage.output_tokens or 0) * pout
              + (usage.cache_read_input_tokens or 0) * pread + w5m * pin * 1.25 + w1h * pin * 2.0) / 1e6
    # web searches are billed on their own: $10 per 1000 (fetching a page costs its tokens only)
    stu = getattr(usage, "server_tool_use", None)
    searches = (getattr(stu, "web_search_requests", 0) or 0) if stu else 0
    return tokens + searches * WEB_SEARCH_USD


on_change = None      # set by the brain: the TV's status bar gets the new numbers


def add(model, usage, channel="voice"):
    """Count one call. -> its price."""
    usd = price(model, usage)
    with _lock:
        d = _load()
        day = d.setdefault(_today(), {"usd": 0.0, "calls": 0, "by_model": {}, "by_channel": {}})
        day["usd"] = round(day["usd"] + usd, 5)
        day["calls"] += 1
        day["by_model"][model] = round(day["by_model"].get(model, 0.0) + usd, 5)
        day["by_channel"][channel] = round(day["by_channel"].get(channel, 0.0) + usd, 5)
        # tokens by model: what the status bar shows (cache read against written)
        t = day.setdefault("tokens", {}).setdefault(model, {"calls": 0, "in": 0, "out": 0, "read": 0, "written": 0})
        t["calls"] += 1
        t["in"] += usage.input_tokens or 0
        t["out"] += usage.output_tokens or 0
        t["read"] += usage.cache_read_input_tokens or 0
        t["written"] += usage.cache_creation_input_tokens or 0
        for k in sorted(d)[:-31]:              # a month of days is enough
            del d[k]
        _save(d)
    if on_change:
        try:
            on_change()
        except Exception as e:
            log("spend on_change:", e)
    return usd


def stats():
    """The status bar's event: today, the month, tokens and cache by model."""
    d = _load()
    day = d.get(_today(), {})
    month = sum(v.get("usd", 0.0) for k, v in d.items() if k.startswith(_today()[:7]))
    models = {}
    for m, t in day.get("tokens", {}).items():
        models[m.replace("claude-", "").replace("-5-5", "")] = dict(t, usd=round(day["by_model"].get(m, 0.0), 4))
    return {"type": "stats", "today": round(day.get("usd", 0.0), 4), "calls": day.get("calls", 0),
            "month": round(month, 4), "limit": DAILY_LIMIT, "models": models}


def today():
    return _load().get(_today(), {"usd": 0.0, "calls": 0, "by_model": {}, "by_channel": {}})


def check():
    """Before a call: raise OverBudget once today's limit is spent, PaidOff when the switch is off."""
    if not paid_on() and not getattr(_forced, "on", False):
        raise PaidOff("the paid API is off (admin page)")
    if DAILY_LIMIT > 0 and today()["usd"] >= DAILY_LIMIT:
        raise OverBudget(f"{today()['usd']:.2f} of {DAILY_LIMIT:.2f} USD")


class PaidOff(OverBudget):
    """The admin page switched the paid API off."""


def summary(days=7):
    d = _load()
    lines = []
    for k in sorted(d)[-days:]:
        v = d[k]
        lines.append(f"{k}: ${v['usd']:.2f}, вызовов {v['calls']}, "
                     + ", ".join(f"{m.replace('claude-', '')} ${x:.2f}" for m, x in v["by_model"].items()))
    return "\n".join(lines) or "Трат пока нет."
