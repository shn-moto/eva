"""The day and the time read by rules (app/core/days.py, app/core/simple.py), the clock stopped at Wed 2026-12-30 22:59.
    python tools/test_days.py
The router's part of each case is what it really answered on the hub (2026-12-30): "tomorrow" for every other day."""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
from core import cmdplan, days, simple, vacuum  # noqa: E402

NOW = [dt.datetime(2026, 12, 30, 22, 59, 14)]


class Clock(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(*NOW[0].timetuple()[:6])


class Day(dt.date):
    @classmethod
    def today(cls):
        return cls(*NOW[0].timetuple()[:3])


class FakeDt:
    datetime, date, time, timedelta = Clock, Day, dt.time, dt.timedelta


simple.dt = days.dt = FakeDt
T = {"day": "tomorrow"}
CASES = [  # phrase, the router's arguments, when (None - no time, "?" - NotSimple: Claude's)
    ("ночью 01.01.2027 в 00:01 напомни купить платы", dict(T, query="купить платы", time="00:01"), "2027-01-01 00:01"),
    ("напомни 5 января в 10:00 позвонить в сервис", dict(T, query="позвонить в сервис", time="10:00"), "2027-01-05 10:00"),
    ("напомни первого января в семь утра поздравить бабушку", dict(T, query="поздравить бабушку", time="07:00"), "2027-01-01 07:00"),
    ("напомни двадцать третьего февраля в девять позвонить деду", dict(T, query="позвонить деду", time="09:00"), "2027-02-23 09:00"),
    ("напомни позвонить врачу 15.01 в 9:30", dict(T, query="позвонить врачу", time="09:30"), "2027-01-15 09:30"),
    ("напомни послезавтра в 9:00 вынести мусор", dict(T, query="вынести мусор", time="09:00"), "2027-01-01 09:00"),
    ("напомни в пятницу в 18:00 забрать посылку", dict(T, query="забрать посылку", time="18:00"), "2027-01-01 18:00"),
    ("напомни в среду в 18:00 забрать посылку", dict(T, query="забрать посылку", time="18:00"), "2027-01-06 18:00"),
    ("напомни в пятницу 1 января в 18:00 забрать", dict(T, query="забрать", time="18:00"), "2027-01-01 18:00"),
    ("напомни в пятницу 5 января в 18:00 забрать", dict(T, query="забрать", time="18:00"), "?"),
    ("напомни через 2 дня в 9:00 полить цветы", dict(T, query="полить цветы"), "2027-01-01 09:00"),
    ("напомни через два дня в девять полить цветы", dict(T, query="полить цветы", time="09:00"), "2027-01-01 09:00"),
    ("напомни через неделю оплатить интернет", dict(query="оплатить интернет", minutes=40320), "2027-01-06 22:59"),
    ("напомни через месяц в 10:00 оплатить", dict(query="оплатить", time="10:00"), "2027-01-30 10:00"),
    ("напомни 15 числа в 12:00 передать показания", dict(T, query="передать показания", time="12:00"), "2027-01-15 12:00"),
    ("напомни 2027-03-08 в 9:00 купить цветы", dict(T, query="купить цветы", time="09:00"), "2027-03-08 09:00"),
    ("напомни завтра в 10:00 купить билет на 5 января", dict(T, query="купить билет на 5 января", time="10:00"), "2026-12-31 10:00"),
    ("напомни в 10:00 купить билет на 5 января", dict(query="купить билет на 5 января", time="10:00"), "?"),
    ("напомни в 10:00 купить билет на 15.01", dict(query="купить билет на 15.01", time="10:00"), "?"),
    ("напомни каждую пятницу в 10:00 полить цветы", dict(query="полить цветы", time="10:00", day="week"), "?"),
    ("напомни по пятницам в 10:00 полить цветы", dict(query="полить цветы", time="10:00"), "?"),
    ("напомни в следующую пятницу в 10:00 полить", dict(T, query="полить", time="10:00"), "?"),
    ("напомни 31 февраля в 10:00 полить", dict(T, query="полить", time="10:00"), "?"),
    ("напомни 5 января купить хлеб", dict(T, query="купить хлеб"), None),
    ("напомни 01.01.2026 в 10:00 купить", dict(T, query="купить", time="10:00"), "2026-01-01 10:00"),      # the calendar refuses it
    ("разбуди меня послезавтра в семь", dict(T, time="07:00"), "2027-01-01 07:00"),
    ("поставь будильник на субботу на 8:00", dict(T, time="08:00"), "2027-01-02 08:00"),
    # as before
    ("напомни проверить ставку завтра в 17:40", dict(T, query="проверить ставку", time="17:40"), "2026-12-31 17:40"),
    ("напомни выключить телевизор через 25 минут", dict(query="выключить телевизор", minutes=25), "2026-12-30 23:24"),
    ("убирать кухню через 5 минут", dict(query="убирать кухню", minutes=300), "2026-12-30 23:04"),
    ("напомни через час что суп", dict(query="суп", minutes=60), "2026-12-30 23:59"),
    ("напомни через 1,5 часа суп", dict(query="суп", minutes=90), "2026-12-31 00:29"),
    ("напомни в шесть позвонить бабушке", dict(query="позвонить бабушке", time="06:00"), "2026-12-31 06:00"),
    ("напомни на завтрашний день в 23:30 сдать отчёт", dict(T, query="сдать отчёт", time="23:30"), "2026-12-31 23:30"),
    ("напомни в 23:30 приготовить завтрак", dict(query="приготовить завтрак", time="23:30"), "2026-12-30 23:30"),
    ("разбуди меня в 7.30", dict(time="07:30"), "2026-12-31 07:30"),
    ("разбуди меня в 10.12", dict(time="10:12"), "2026-12-31 10:12"),
    ("разбуди меня в семь вечера", dict(T, time="19:00"), "2026-12-31 19:00"),
    ("напомни сегодня в 23:30 закрыть окно", dict(query="закрыть окно", time="23:30"), "2026-12-30 23:30"),
]
bad = 0


def check(name, got, want):
    global bad
    if got != want:
        bad += 1
        print(f"BAD {name!r}: {got}, want {want}")


for text, r, want in CASES:
    try:
        t = simple.when(dict(r, _text=text), nearest="query" in r)
        got = t and t.strftime("%Y-%m-%d %H:%M")
        if r.get("query"):
            simple._check_remind(text, r["query"])
    except simple.NotSimple:
        got = "?"
    check(text, got, want)

# the router is off: the short command by rules -> (the time, what is left to remind of)
for said, want in [("ночью 01.01.2027 в 00:01 купить платы", ("2027-01-01 00:01", "ночью купить платы")),
                   ("5 января в 10:00 позвонить", ("2027-01-05 10:00", "позвонить")),
                   ("послезавтра в 9:00 вынести мусор", ("2027-01-01 09:00", "вынести мусор")),
                   ("завтра в 6", ("2026-12-31 06:00", "")), ("завтра 7", ("2026-12-31 07:00", "")),
                   ("7:30", ("2026-12-31 07:30", "")), ("7.30", ("2026-12-31 07:30", "")),
                   ("через 20 минут выключить суп", ("2026-12-30 23:19", "выключить суп")),
                   ("каждую пятницу в 10:00 полить", None), ("в следующий вторник в 10:00 полить", None)]:
    r = simple.time_by_rules(said)
    got = r and (simple.when(dict(r, _text="ева напомни " + said), nearest=True).strftime("%Y-%m-%d %H:%M"), r["query"])
    check("@напомни " + said, got, want)

for spec, want in [("5:00", "2026-12-31 05:00"), ("завтра 7:30", "2026-12-31 07:30"), ("23:30", "2026-12-30 23:30"),
                   ("через 20 мин", "2026-12-30 23:19"), ("+20", "2026-12-30 23:19")]:
    check(f"({spec})", cmdplan.when(spec).strftime("%Y-%m-%d %H:%M"), want)

# a person after «напомни» is still Claude's, a date is not a person
for text, what, want in [("напомни первого января в 7 купить хлеб", "купить хлеб", True),
                         ("напомни маше 5 января в 7 купить хлеб", "купить хлеб", False),
                         ("напомни 5 января маше в 7 купить хлеб", "купить хлеб", False)]:
    try:
        simple._check_remind(text, what)
        got = True
    except simple.NotSimple:
        got = False
    check(text, got, want)

# the vacuum never starts at once for another day
for text, want in [("убери зал послезавтра в 10:00", "2027-01-01 10:00"), ("убери зал завтра", "?"), ("убери зал", "now"),
                   ("убери зал сегодня", "now"), ("убери зал каждую пятницу в 10:00", "?"), ("убери зал в 5:00", "2026-12-31 05:00")]:
    vacuum.where_from, vacuum.act = (lambda *a: "зал"), (lambda *a: "now")
    cmdplan.vacuum_at = lambda t, room, person: (t.strftime("%Y-%m-%d %H:%M"), None)
    person = type("P", (), {"may": lambda self, x: True})()
    try:
        got = simple.run("vacuum", {"action": "start", "query": "зал", "_text": text}, person)[0]
    except simple.NotSimple:
        got = "?"
    check(text, got, want)

# the forecast and the calendar for the day said, not for tomorrow
for text, day, want in [("что у меня в пятницу", "tomorrow", dt.date(2027, 1, 1)), ("что у меня завтра", "tomorrow", "tomorrow"),
                        ("погода послезавтра", "tomorrow", dt.date(2027, 1, 1)), ("погода на неделю", "week", "week"),
                        ("погода на следующей неделе", "week", "week"), ("какая погода сегодня", "today", "today"),
                        ("какая погода", "today", "today"), ("что в календаре 5 января", "today", dt.date(2027, 1, 5))]:
    check(text, simple._brief_day({"day": day, "_text": text}, "today"), want)

for t, want in [(dt.datetime(2027, 1, 1, 0, 1), "1 января 2027 в 0:01"), (dt.datetime(2026, 12, 31, 0, 1), "завтра в 0:01"),
                (dt.datetime(2026, 12, 30, 23, 5), "23:05")]:
    check("say", simple._say_time(t), want)
print("bad:", bad)
sys.exit(bool(bad))
