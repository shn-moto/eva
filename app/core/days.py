"""The day said in a phrase, read by rules: «01.01.2027», «5 января», «первого января», «15 числа», «послезавтра»,
«в пятницу», «через 2 дня», «через неделю».

The local router knows only "tomorrow" and says it for ANY other day (2026-12-30: «01.01.2027 в 00:01 напомни ...»
was set for the coming midnight; so were «5 января», «послезавтра», «в пятницу», and «каждую пятницу» came as once).
A day that is said but cannot be read for sure raises Unclear: better asked of Claude than set for a wrong day."""
import datetime as dt
import re

MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря")
_ONES = ("первого", "второго", "третьего", "четвертого", "пятого", "шестого", "седьмого", "восьмого", "девятого")
_ORD = {w: i for i, w in enumerate(_ONES + (
    "десятого", "одиннадцатого", "двенадцатого", "тринадцатого", "четырнадцатого", "пятнадцатого", "шестнадцатого",
    "семнадцатого", "восемнадцатого", "девятнадцатого", "двадцатого"), 1)}
_ORD.update({f"двадцать {w}": 20 + i for i, w in enumerate(_ONES, 1)}, тридцатого=30)
_ORD["тридцать первого"] = 31
_NUM = {"один": 1, "одну": 1, "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5, "шесть": 6, "семь": 7,
        "восемь": 8, "девять": 9, "десять": 10}
_WEEK = ("понедельник", "вторник", "среду", "четверг", "пятницу", "субботу", "воскресенье")

_D = r"(?P<d>\d{1,2}(?:-?го)?|" + "|".join(sorted(_ORD, key=len, reverse=True)) + ")"
_PRE = r"(?<![\w.:])(?:(?:в|во|на|к)\s+)?"
_FULL = re.compile(_PRE + r"(?:(?P<y>\d{4})-(?P<m>\d{2})-(?P<d>\d{2})|"
                          r"(?P<d2>\d{1,2})[./-](?P<m2>\d{1,2})[./-](?P<y2>\d{4}|\d{2}))(?:\s*г(?:ода|\.)?)?(?![\w:])")
_NAMED = re.compile(_PRE + _D + r"\s+(?P<m>" + "|".join(MONTHS) + r")(?:\s+(?P<y>\d{4})(?:\s*г(?:ода|\.)?)?)?(?![\w:])")
_NTH = re.compile(_PRE + _D + r"\s+числа(?!\w)")
_SHORT = re.compile(r"(?<![\w.:])(?P<pre>(?:в|во|на|к)\s+)?(?P<d>\d{1,2})\.(?P<m>\d{2})(?![\w:]|\.\d)")
_TIME = re.compile(r"(?<![\w.:])\d{1,2}[:.]\d{2}(?![\w:]|\.\d)|(?<!\w)(?:в|к|на)\s+\d{1,2}(?![\w:]|\.\d)"
                   r"|(?<!\w)\d{1,2}\s+(?:утра|ночи|дня|вечера|час)")
_REL = re.compile(r"(?<!\w)через\s+(?:(?P<n>\d+|" + "|".join(_NUM) + r")\s+)?(?P<u>день|дня|дней|недел[юиь]|месяц(?:а|ев)?)(?!\w)")
_WORD = re.compile(r"(?<!\w)(?:на\s+)?(сегодня|завтра|послезавтра)(?:(?<=а)шний\s+день)?(?!\w)")
_WDAY = re.compile(_PRE + r"(?:(?:эту|этот|это|ближайш\w+)\s+)?(" + "|".join(_WEEK) + r")(?!\w)")
# said, but not one day: a repeat, «в следующую пятницу» (this week's or the next one's?), a year in words
_ODD = re.compile(r"(?<!\w)(?:кажд\w+\s+(?:\d+|день|утро|вечер|ночь|час\w*|минут\w*|недел\w+|месяц\w*|год\w*|рабоч\w+|будн\w+|выходн\w+)"
                  r"|ежедневн\w*|еженедельн\w*|ежемесячн\w*|по\s+(?:будн\w+|выходным|утрам|вечерам|ночам)|на\s+выходных|в\s+выходные"
                  r"|(?:на\s+)?следующ\w+\s+(?:недел\w+|месяц\w*|год\w*)|две\s+тысячи"
                  r"|через\s+(?:\w+\s+)?(?:дн\w+|недел\w+|месяц\w*|год\w*|лет)"
                  r"|(?:кажд\w+\s+|следующ\w+\s+|по\s+)?(?:понедельник|вторник|сред[уаы]м?|четверг|пятниц|суббот|воскресень)\w*)(?!\w)")


class Unclear(ValueError):
    """A day is said, and which one is not sure."""


def label(d, today=None):
    """«5 января», with the year when it is not this one."""
    return f"{d.day} {MONTHS[d.month - 1]}" + (f" {d.year}" if d.year != (today or dt.date.today()).year else "")


def _month(y, m, n):
    m += n
    return y + (m - 1) // 12, (m - 1) % 12 + 1


def _num(s):
    return _ORD.get(s) or int(re.match(r"\d+", s).group())


def _yearless(d, m, today):
    """The next such date, today included. 29 February: the next leap year."""
    for y in range(today.year, today.year + 9):
        try:
            t = dt.date(y, m, d)
        except ValueError:
            continue
        if t >= today:
            return t
    raise ValueError(f"no such date: {d}.{m}")


def split(text, today=None, subject=False):
    """-> ([(date, kind)], [what is said unclearly], the text without them all). kind: date | week | rel | word.
    subject: the text is only what to remind of, its time cut out by the router - «билет на 15.01» is a date there."""
    today = today or dt.date.today()
    low = (text or "").lower().replace("ё", "е")
    body, found, odd = text or "", [], []

    def cut(m):
        nonlocal low, body
        gap = " " * (m.end() - m.start())
        low = low[:m.start()] + gap + low[m.end():]
        body = body[:m.start()] + gap + body[m.end():]

    def take(rx, kind, read, ok=lambda m: True):
        for m in list(rx.finditer(low)):            # a cut keeps the length: the places found stay true
            if not ok(m):
                continue
            try:
                found.append((read(m), kind))
            except (ValueError, OverflowError):
                odd.append(m.group().strip())       # «31 февраля»
            cut(m)

    def full(m):
        y = int(m["y"] or m["y2"])
        return dt.date(y + 2000 if y < 100 else y, int(m["m"] or m["m2"]), int(m["d"] or m["d2"]))

    def named(m):
        d, mon = _num(m["d"]), MONTHS.index(m["m"]) + 1
        return dt.date(int(m["y"]), mon, d) if m["y"] else _yearless(d, mon, today)

    def nth(m):
        d = _num(m["d"])
        for n in range(12):
            y, mon = _month(today.year, today.month, n)
            try:
                t = dt.date(y, mon, d)
            except ValueError:
                continue
            if t >= today:
                return t
        raise ValueError(d)

    def rel(m):
        n = int(_NUM.get(m["n"]) or m["n"] or 1)
        if m["u"].startswith("месяц"):
            y, mon = _month(today.year, today.month, n)
            return dt.date(y, mon, today.day)       # the 31st in a month of 30 - unclear
        return today + dt.timedelta(days=n * (7 if m["u"].startswith("недел") else 1))

    def short(m):
        """«15.01» is a date only beside a time: «в 7.30» alone is half past seven, «в 10.12» after «в» too."""
        return (1 <= int(m["m"]) <= 12 and 1 <= int(m["d"]) <= 31 and (m["pre"] or "").strip() not in ("в", "во", "к")
                and (subject or _TIME.search(low[:m.start()] + " " * (m.end() - m.start()) + low[m.end():])))

    take(_FULL, "date", full)
    take(_NAMED, "date", named)
    take(_NTH, "date", nth)
    take(_SHORT, "date", lambda m: _yearless(int(m["d"]), int(m["m"]), today), short)
    take(_REL, "rel", rel)
    take(_WORD, "word", lambda m: today + dt.timedelta(days=("сегодня", "завтра", "послезавтра").index(m.group(1))))
    # «каждую пятницу», «в следующую пятницу» are left for _ODD
    take(_WDAY, "week", lambda m: today + dt.timedelta(days=(_WEEK.index(m.group(1)) - today.weekday()) % 7),
         lambda m: not re.search(r"(?:кажд|следующ)\w+\s*$", low[:m.start()]))
    for m in list(_ODD.finditer(low)):
        odd.append(m.group().strip())
        cut(m)
    return found, odd, body


def day(text, query="", today=None):
    """The day the phrase is about -> (date, kind) or None (none said, or «сегодня»: the hour decides). `query`: the
    subject the router cut out - a day in it is the subject's («завтра в 10 купить билет на 5 января» is tomorrow);
    when it is the only one, whose it is is not sure. Raises Unclear."""
    today = today or dt.date.today()
    found, odd, _ = split(text, today)
    if not found and not odd:
        return None
    if query:
        qf, qo, _ = split(query, today, subject=True)
        for x in qf:
            if x in found:
                found.remove(x)
        for x in qo:
            if x in odd:
                odd.remove(x)
    if odd or not found:
        raise Unclear(f"which day: {', '.join(odd) or 'the one in the subject?'}")
    exact = {d for d, k in found if k != "week"}
    # «в пятницу 15 января»: the weekday only repeats the date
    if exact and all(d.weekday() in {x.weekday() for x in exact} for d, k in found if k == "week"):
        found = [x for x in found if x[1] != "week"]
    if len({d for d, _ in found}) > 1:
        raise Unclear("two days: " + ", ".join(f"{d:%d.%m.%Y}" for d, _ in found))
    return None if found[0][0] == today and found[0][1] == "word" else found[0]
