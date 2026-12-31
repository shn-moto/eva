"""Standard commands: done by rules, without Claude (user, todo 1, 2026-12-04: the usual scenarios are
easy to classify and script, and need no paid API). The local router (core/router.py) recognises them and
fills the arguments; this module checks them and acts with the same tools Claude has:

    device_wake      «включи комп»                         -> core/devices.py (tool wake_device)
    weather          «погода на завтра / на неделю»         -> skills/weather brief (home only)
    alarm_set        «поставь будильник на 3:00», «разбуди меня в 7»  -> calendar_add action alarm, once
    remind           «напомни выключить суп через час»      -> calendar_add action remind, once
    timer            «таймер на 10 минут»                   -> calendar_add action remind
    photo_indexing   «запусти индексацию», «как идёт индексация»  -> photo_indexing (admins)
    photo_search     any request for photos in plain words -> photolib's own AI search (skills/photos ask): the phrase
                     goes there as said, the router only recognises it; the photos go on the TV / an album
    calendar_day     «что у меня завтра», «что в календаре на неделю»  -> skills/calendar day_brief
    power            «сколько потребляем электричества»     -> skills/power brief (adults)
    youtube_play     «включи на ютубе ...», «новое из моих подписок»  -> core/youtube.py, the TV's YouTube app
    youtube_stop     «выключи ютуб»
    youtube_link     «привяжи мой ютуб» (a sure voice or Telegram) / «отвяжи»
    imaginarium      «загадывай», «загадано ...», «угадывай»  -> core/imaginarium.py: the one that is not the router's
                     (fixed words, parse()) and does cost a Claude call, its own small one
    where            «где Иван», «где я», «покажи Машу на карте»  -> core/mesh.py: the last point of their Meshtastic board;
                     aloud - the place in words + a map on the TV, in Telegram - with a live map. No board - Claude's (who_heard)
    vacuum           «запусти пылесос», «убери зал», «пылесос на базу», «где пылесос»  -> core/vacuum.py (tool vacuum)

A repeat («каждый день», «по будням»), a reminder for someone else, another city's weather: the router
gives them to Claude. The voice (dialog.local), Telegram's free text (route_text) and Telegram's short
commands (core/commands.py) all come here; each returns (the answer, (tool, input, result)) so the action
lands in the history as a real tool call - else she redoes it."""
import datetime as dt
import re

from core import days, router
from core.util import log

INTENTS = ("device_wake", "weather", "alarm_set", "remind", "timer", "photo_indexing", "photo_search", "calendar_day",
           "power", "youtube_play", "youtube_stop", "youtube_link", "vacuum", "imaginarium", "where")
TEXT_MAX = 200               # longer Telegram text is a conversation, never a standard command


def _hm(s):
    m = re.fullmatch(r"\s*(\d{1,2})[:.](\d{2})\s*", str(s or ""))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None
    return int(m.group(1)), int(m.group(2))


def when(r, nearest=False):
    """The time said in the phrase itself when it is plain there (said_time), else the router's: it read «через 5
    минут» as 300 minutes (2026-12-11). -> a datetime in the future, or None."""
    return said_time(r.get("_text"), r.get("query")) or _when(r, nearest)


def _day(text, query=""):
    """The day said in the phrase (core/days.py). -> (date, kind) or None; NotSimple when it is not sure which."""
    try:
        return days.day(text, query or "")
    except days.Unclear as e:
        raise NotSimple(str(e))


def _when(r, nearest=False):
    """The router's time -> a datetime in the future, or None.
    minutes: from now; time "HH:MM" (+ day tomorrow): the next such moment. nearest: «в шесть» is the
    nearer of 6:00 and 18:00 (a reminder); an alarm keeps the hour as said («в 7» = 7:00).
    A day said in the phrase wins over the router's "tomorrow" (2026-12-30: it said so for 01.01.2027); the hour is
    then as said, and a date already past is returned as it is - the calendar refuses it aloud."""
    now = dt.datetime.now().replace(second=0, microsecond=0)
    said = _day(r.get("_text"), r.get("query"))
    if said:
        day, kind = said
        hm = _hm(r.get("time"))
        if hm:
            t = dt.datetime.combine(day, dt.time(*hm))
            return t + dt.timedelta(days=7) if kind == "week" and t <= now else t
        # «через неделю» alone: at this very hour; the router's minutes for it were 40320 (4 weeks)
        return dt.datetime.combine(day, now.time()) if kind == "rel" else None
    if r.get("minutes"):
        m = int(r["minutes"])
        return now + dt.timedelta(minutes=m) if 0 < m <= 7 * 24 * 60 else None
    hm = _hm(r.get("time"))
    if not hm:
        return None
    t = now.replace(hour=hm[0], minute=hm[1])
    # "tomorrow" only when said (above): the router put it on «разбуди меня в семь вечера» at 17:28 (2026-12-04)
    if r.get("day") == "tomorrow" and not r.get("_text"):
        return t + dt.timedelta(days=1)
    cands = [t, t + dt.timedelta(days=1)]
    if nearest and hm[0] < 12 and not r.get("part"):         # «6 утра» is the morning (time_by_rules)
        cands += [t + dt.timedelta(hours=12)]
    return min(c for c in cands if c > now)


# what may follow «напомни» in a reminder to oneself; a word outside it is a person (dative): «напомни Маше»
SELF_NEXT = {"мне", "нам", "пожалуйста", "через", "в", "во", "к", "завтра", "сегодня", "послезавтра", "утром", "вечером",
             "днём", "днем", "ночью", "что", "чтобы", "про", "о", "об", "ещё", "еще"}


def _brief_day(r, default):
    """The day a forecast or the calendar is asked for: today | tomorrow | week, or the date said - the router
    has only the first three, «что у меня в пятницу» was answered with tomorrow (2026-12-30)."""
    day = r.get("day") if r.get("day") in ("today", "tomorrow", "week") else default
    said = _day(r.get("_text")) if day != "week" else None
    if not said:
        return day
    return "tomorrow" if said[0] == dt.date.today() + dt.timedelta(days=1) else said[0]


def _check_remind(text, what):
    """The router's reminder against the phrase itself (2026-12-04): «напомни маше в шесть купить хлеб» came as
    a reminder to the asker, and «напомни через час что суп» as «выключить суп» (copied from an example)."""
    if not text:
        return
    words = re.findall(r"\w+", days.split(text)[2].lower())      # «напомни первого января ...» is not for a person
    i = next((k for k, w in enumerate(words) if w.startswith("напомн")), None)
    if i is not None and i + 1 < len(words):
        nxt = words[i + 1]
        first = (re.findall(r"\w+", what.lower()) or [""])[0]
        if nxt not in SELF_NEXT and not nxt.isdigit() and nxt != first:
            raise NotSimple(f"a reminder for «{nxt}»?")
    stems = {w[:5] for w in re.findall(r"\w+", text.lower())}
    if any(w[:5] not in stems for w in re.findall(r"\w+", what.lower())):
        raise NotSimple(f"«{what}» is not in the phrase")


def _say_time(t):
    now = dt.datetime.now()
    day = "" if t.date() == now.date() else "завтра в " if t.date() == now.date() + dt.timedelta(days=1) \
        else days.label(t) + " в "
    return f"{day}{t.hour}:{t.minute:02d}"


def said_time(text, query=""):
    """A time said in the phrase -> a datetime ahead, or None: «в 5:00», «в 5 утра», «в 7 часов вечера», «завтра в 6:30»,
    «через 20 минут», «через час». A bare «в 5» is not taken (a number of something). A vacuum start with a time
    goes to the calendar (2026-12-10: «Отправь максима убирать зал в 5:00» started it at 23:50 at once).
    The day is taken out first: «через 2 дня» was 2 minutes, «на 01.01.2027» was 1:01 (2026-12-30)."""
    low = days.split(text)[2].lower()
    m = re.search(r"через\s+(\d+(?!\d|[.,]\d)|полчаса|час)\s*(мин\w*|час\w*|ч(?!\w))?", low)
    if m:
        g, unit = m.group(1), m.group(2) or ""
        mins = 30 if g == "полчаса" else 60 if g == "час" else int(g) * (60 if unit.startswith("ч") else 1)
        return _when({"minutes": mins})
    for m in re.finditer(r"(?<!\w)(?:в|к|на)\s+(\d{1,2})(?:[:.](\d{2})|(\s*час\w*))?(?:\s+(утра|ночи|дня|вечера))?(?!\w)", low):
        if not (m.group(2) or m.group(3) or m.group(4)):
            continue
        h, mi, part = int(m.group(1)), int(m.group(2) or 0), m.group(4)
        if part in ("дня", "вечера") and h < 12:
            h += 12
        elif part == "ночи" and h == 12:
            h = 0
        if h > 23 or mi > 59:
            continue
        return _when({"time": f"{h}:{mi:02d}", "_text": text, "query": query})
    return None


def _vacuum_said(text):
    """The phrase is to the vacuum, not a reminder: it names the robot (by its name in the profile, or «пылесос»)
    and asks nothing to be reminded."""
    low = (text or "").lower()
    if not low or re.search(r"напомн|не забуд", low):
        return False
    from core import vacuum
    name = (vacuum.conf().get("name") or "").lower()
    words = re.findall(r"\w+", low)
    return bool(re.search(r"пылес", low) or (len(name) >= 4 and any(w.startswith(name[:5]) for w in words)))


class NotSimple(Exception):
    """The phrase lacks what a rule needs (no time, nothing to remind of): Claude's, not a question back -
    «напомни Маше купить хлеб» came as remind without a time, and it is a reminder for someone else."""


def run(intent, r, person, ask=False):
    """-> (answer, (tool, input, result) or None). ask: a short command asked for it - a missing time is
    asked back; otherwise NotSimple (the caller gives the phrase to Claude)."""
    if intent == "device_wake":
        from core import devices
        inp = {"name": (r.get("query") or "").strip()}
        if not person.may("adult"):
            out = "Компьютер включаю только взрослым из семьи."
            return out, ("wake_device", inp, out)
        tell = None
        if person.channel != "voice" and person.name:
            from skills.home import send
            from core.identity import Person
            tell = lambda text: send({"name": person.name, "text": text}, Person("Ева"))
        ok, out = devices.wake(inp["name"], tell)
        return out, ("wake_device", inp, out)
    if intent == "vacuum":
        from core import vacuum
        inp = {"action": r.get("action") if r.get("action") in vacuum.ACTIONS else "status"}
        if inp["action"] == "start":
            # the router may drop the room («на кухне», 2026-12-06): the phrase itself is checked too
            where = vacuum.where_from(r.get("query"), r.get("_text") or "")
            if where:
                inp["room"] = where
        if inp["action"] not in ("status", "locate") and not person.may("known"):
            out = "Пылесосом командую только для семьи."
            return out, ("vacuum", inp, out)
        t = said_time(r.get("_text")) if inp["action"] == "start" else None
        if t:
            from core import cmdplan
            return cmdplan.vacuum_at(t, inp.get("room", ""), person)
        if inp["action"] == "start" and _day(r.get("_text")):
            raise NotSimple("another day without a time")        # «убери зал завтра» started it at once
        out = vacuum.act(inp["action"], inp.get("room", ""))
        return out, ("vacuum", inp, out)
    if intent == "imaginarium":
        from core import imaginarium
        return imaginarium.run(r, person)
    if intent == "where" and _vacuum_said(r.get("_text")):
        return run("vacuum", dict(r, action="locate"), person, ask)      # «где Максим» is the robot
    if intent == "where":
        return _where(r, person)
    if intent == "weather":
        from skills import weather
        day = _brief_day(r, "today")
        out = weather.brief(day)
        return out, ("weather", {"days": 2 if day in ("today", "tomorrow") else 7 if day == "week" else 16}, out)
    if intent == "calendar_day":
        from skills import calendar
        day = _brief_day(r, "tomorrow")
        if not person.may("known"):
            return "Не узнала голос: календарь рассказываю знакомым.", None
        out = calendar.day_brief(day)
        n = {"today": 2, "tomorrow": 2, "week": 7}.get(day) or max(1, min(60, (day - dt.date.today()).days + 1))
        return out, ("calendar_list", {"days": n}, out)
    if intent == "power":
        from skills import power
        if not person.may("adult"):
            return "Про электричество рассказываю взрослым.", None
        out = power.brief()
        return out, ("power_devices", {}, out)
    if intent.startswith("youtube_"):
        return _youtube(intent, r, person)
    if intent == "photo_search":
        return _photos(r, person)
    if intent == "photo_indexing":
        from skills import photos
        action = r.get("action") if r.get("action") in ("start", "status", "stop") else "status"
        if not person.may("admin"):
            out = "Индексацию запускают только администраторы фотоархива."
        else:
            out = photos.index({"action": action}, person)
        return out, ("photo_indexing", {"action": action}, out)
    if intent == "remind" and _vacuum_said(r.get("_text")):
        # «Отправь Максима убирать кухню через 5 минут» came as a reminder «убирать кухню» (2026-12-11)
        log(f"simple: remind names the vacuum, no «напомни» - vacuum")
        return run("vacuum", dict(r, action="start"), person, ask)
    if intent in ("alarm_set", "remind", "timer"):
        from skills import calendar
        if not person.may("known"):
            return "Не узнала голос: будильники и напоминания ставлю знакомым.", None
        t = when(r, nearest=intent == "remind")
        if not t and not ask:
            raise NotSimple("no time")
        if not t:
            return ("На какое время? Скажи, например, «в 7:30» или «через 20 минут»." if intent != "timer"
                    else "На сколько минут?"), None
        if intent == "alarm_set":
            args = {"title": "будильник", "when": t.strftime("%Y-%m-%d %H:%M"), "action": "alarm"}
            ok = f"Будильник на {_say_time(t)}."
        else:
            what = (r.get("query") or "").strip(" .,!") if intent == "remind" else ""
            if intent == "timer":
                what = f"прошло {int(r.get('minutes') or 0)} мин, таймер"
            elif what:
                _check_remind(r.get("_text"), what)
            if not what:
                if not ask:
                    raise NotSimple("nothing to remind of")
                return "О чём напомнить?", None
            args = {"title": what[:60], "when": t.strftime("%Y-%m-%d %H:%M"), "action": "remind", "text": what}
            ok = (f"Таймер на {int(r.get('minutes') or 0)} мин." if intent == "timer"
                  else f"Напомню {_say_time(t)}: {what}.")
        out = calendar.add(args, person)
        return (ok if out.startswith("Добавила") else out), ("calendar_add", args, out)
    raise ValueError(f"not a standard command: {intent}")


def _where(r, person):
    """Where a family member is by their Meshtastic board (core/mesh.py). Family only: it is where somebody is now.
    Which of them asks matters only for «где я» and where their mothers differ: «где папа» from one of the sisters is
    answered though the voice base cannot tell them apart (user, 2026-12-30)."""
    from core import mesh
    name = (r.get("query") or "").strip(" .,!?")
    me = name.lower() in ("", "я", "меня", "мы")
    if name.lower() == "" and not re.search(r"\b(я|мы|меня)\b", (r.get("_text") or "я").lower()):
        raise NotSimple("where is who?")
    said = name
    sure = person.known and not person.guessed
    if not sure and person.kin and not me:
        from core import identity
        names = {mesh.meant(said, identity.from_voice(k, True)) for k in person.kin}
        if len(names) > 1:                  # «мама» is another one for each of them
            return "Не уверена, чей это голос. Скажи ещё раз чуть дольше.", None
        log(f"where: surely family, one of {person.kin}")
        name, sure, person = names.pop(), True, identity.GUEST      # not told who: a child's answer, no «ты»
    else:
        name = mesh.meant(name, person)
    if not person.known and not sure and not person.kin:
        return "Не узнала голос: где кто из семьи, рассказываю только своим.", None
    if me and not person.known:
        return "Не уверена, чей это голос. Скажи ещё раз чуть дольше.", None
    hit = mesh.node_of(person=person) if me else mesh.node_of(name)
    label = hit[1] if hit else mesh.relative(person=person) if me else mesh.relative(name)
    if not label:
        raise NotSimple(f"«{name or person.name}» is not of the family")
    if not sure:
        return "Не уверена, чей это голос. Скажи ещё раз чуть дольше.", None
    alone = person.known and not person.guessed         # told who: «ты» when they ask about themselves
    if not hit:                                  # no board: at home or not, by the phone and the voice
        out = mesh.tell_home(label, person, me=me or alone and mesh.relative(person=person) == label)
        if not out and name != said:             # «мама» without a phone or a voice here: Claude knows no more
            out = f"Где {label}, не знаю: ни её телефона в домашней сети, ни голоса у колонки за последнее время не было."
        if not out:
            raise NotSimple(f"no sign of «{label}»")                     # Claude has who_heard and the cameras
        return out, ("family_position", {"name": label}, out)
    secs = mesh.live_secs(r.get("_text"))
    out, show = mesh.tell(*hit, person, me=me or alone and mesh.node_of(person=person) == hit, secs=secs)
    if show and person.channel != "voice":
        r["_show"] = show
    elif show:
        from core import meshmap
        meshmap.show(*hit)                       # the map on the TV, if it is on (user, 2026-12-24)
    return out, ("family_position", {"name": hit[1]}, out)


def _photos(r, person):
    """A photo search without Eva's Claude (user, 2026-12-08): photolib's assistant reads the phrase. The show
    goes back in r["_show"] (the TV / a Telegram album); the history gets a photo_search call with the filters
    used and the first photos' metadata - «кто на третьем?» is then Claude's, from that."""
    from skills import photos
    import photolib
    text = re.sub(r"^\W*ева\W+", "", (r.get("_text") or "").strip(), flags=re.I) or r.get("_text") or ""
    if not person.may("search.text"):
        return "Фотоархив показываю семье.", None
    res, f = photos.ask(text, person)
    if isinstance(res, str):
        return res, ("photo_search", {"title": text[:60]}, res)
    r["_show"] = res.show
    try:
        persons, _ = photolib.tree()
    except OSError:
        persons = {}
    inp = {k: v for k, v in (("query", f.get("query")), ("date_from", f.get("date_from")), ("date_to", f.get("date_to")),
                             ("place", f.get("place")), ("title", res.show["title"])) if v}
    if f.get("person_ids"):
        inp["people"] = [persons[i]["name"] for i in f["person_ids"] if i in persons]
    n, title = len(res.show["items"]), res.show["title"]
    out = f"Показываю: {title}." if person.channel == "voice" else f"{title}: {n} фото."
    if f.get("note"):                 # not what was asked: said as it is, never passed off as found
        out = f["note"] if person.channel == "voice" else f"{f['note']} {out}"
    return out, ("photo_search", inp, res.text)


def _youtube(intent, r, person):
    """YouTube on the TV (todo 3). Its failures are answers, never Claude's: nothing there to reason about.
    Started aloud, the TV shows it - no word on success (as music, 2026-11-26); in Telegram she says what."""
    from core import youtube
    try:
        if intent == "youtube_stop":
            out = youtube.stop()
            return ("" if person.channel == "voice" else out), ("youtube_stop", {}, out)
        if intent == "youtube_link":
            if r.get("action") == "stop":
                # only on its word: the 4B router took «моего аккаунта ни одного», said about the TV's
                # YouTube, for an unlink (2026-12-12 09:14; a surely known voice would have lost the account)
                if not re.search(r"отвя[жз]", (r.get("_text") or "").lower()):
                    return "Не расслышала. Повтори, пожалуйста.", None
                if not person.known or person.guessed:
                    # «Не узнала голос: отвязываю ютуб по ...» was heard as «I am unlinking it» (2026-12-12)
                    return "Ничего не отвязала: не уверена, чей это голос.", None
                out = youtube.unlink(person)
                return out, ("youtube_unlink", {}, out)
            if not person.known or person.guessed:
                # an account is tied to a voice: a guess may be the sister (todo 2, 2026-12-05)
                return "Не уверена, чей это голос, - ютуб привязываю к знакомому голосу. Скажи ещё раз чуть дольше.", None
            from skills.home import notify
            if person.channel == "voice":
                send_code = lambda text: notify(person, text)

                def tell(text):
                    if not notify(person, text):
                        import dialog
                        dialog.VOICE.say(text)
            else:
                send_code, tell = (lambda text: False), (lambda text: notify(person, text))
            out = youtube.link(person, send_code, tell)
            return out, ("youtube_link", {}, out)
        feed = r.get("feed") if r.get("feed") in ("search", "subscriptions", "liked", "playlist") else "search"
        inp = {"feed": feed, "query": (r.get("query") or "").strip()}
        # the order only on its word: the 4B router sorts by date half the searches unasked (2026-12-05:
        # «клип металлики», «разбор партии карлсена» came back newest-first)
        said = (r.get("_text") or "").lower()
        if feed == "search" and r.get("order") in ("date", "views") and re.search(
                {"date": r"последн|нов(ое|ый|ая|ые|ого|енько)|свеж|сегодня|вчера", "views": r"популярн|просматр|топ"}[r["order"]], said):
            inp["order"] = r["order"]
        out, result = youtube.play(feed, inp["query"], person, inp.get("order"))
        return ("" if person.channel == "voice" else out), ("youtube_play", inp, result)
    except youtube.NotReady as e:
        return str(e), None
    except (OSError, ValueError) as e:
        log(f"simple: {intent}: {e!r}")
        return f"С ютубом не вышло: {str(e)[:120]}", None


def time_by_rules(text):
    """The time and the subject of a short command read without the router -> {"time" | "minutes", "day", "query"} or
    None: «7:30», «завтра в 6», «7 вечера», «через 20 минут выключить суп» (2026-12-26: @будильник and @напомни were
    dead while the GPU was photolib's). Digits only; the day is core/days.py's, a repeat is not guessed."""
    try:
        said = days.day(text)
    except days.Unclear:
        return None
    text = days.split(text)[2]
    low = " " + (text or "").lower().replace("ё", "е") + " "
    out = {}
    m = re.search(r"(?<!\w)через\s+(?:(полчаса)|(\d+)?\s*(мин\w*|м|час\w*|ч))(?!\w)", low)
    if m:
        out["minutes"] = 30 if m.group(1) else int(m.group(2) or 1) * (60 if m.group(3).startswith("ч") else 1)
    else:
        m = (re.search(r"(?<!\w)(?:(?:в|на|к)\s+)?(\d{1,2})[:.](\d{2})(?:\s+(утра|ночи|дня|вечера))?(?![\w.:])", low)
             or re.search(r"(?<!\w)(?:(?:в|на|к)\s+)?(\d{1,2})()(?:\s*час\w*)?\s+(утра|ночи|дня|вечера)(?!\w)", low)
             or re.search(r"(?<!\w)(?:в|на|к)\s+(\d{1,2})()()(?:\s*час\w*)?(?![\w.:])", low)
             or re.fullmatch(r"\s*(?:завтра\s+)?(\d{1,2})()()\s*", low))
        if not m:
            return None
        h, mi, part = int(m.group(1)), int(m.group(2) or 0), m.group(3)
        if part in ("дня", "вечера") and h < 12:
            h += 12
        elif part == "ночи" and h == 12:
            h = 0
        if h > 23 or mi > 59:
            return None
        out["time"], out["part"] = f"{h:02d}:{mi:02d}", part
        if said and said[0] == dt.date.today() + dt.timedelta(days=1):
            out["day"] = "tomorrow"         # another day: when() reads it in the phrase again
    i, j = max(0, m.start() - 1), m.end() - 1                 # low has one space more in front
    body = (text or "")
    left = "" if m.re.pattern.startswith(r"\s*(?:завтра") else body[:i] + " " + body[j:]
    out["query"] = " ".join(re.sub(r"(?i)(?<!\w)(?:завтра|сегодня)(?!\w)", " ", left).split()).strip(" .,!-")
    return out


# the standard commands Telegram's free text may take without Claude (the voice has the whole catalog)
TEXT_OK = set(INTENTS) | {"time"}


def route_text(text, person):
    """Telegram's free text: a standard command -> (answer, call, shows) done here; None - Claude's."""
    t = text.strip()
    if not t or len(t) > TEXT_MAX or t.startswith(("/", "@")) or "[прислан файл:" in t:
        return None
    from core import imaginarium
    r = imaginarium.parse(t) or router.route(t, named=True, in_dialog=True)
    if r is None:                       # the router is off (photolib has the GPU): the vacuum by rules
        from core import vacuum
        hit = vacuum.by_rules(t)
        r = hit and dict(hit, intent="vacuum")
    if not r or r.get("intent") not in TEXT_OK:
        return None
    r["_text"] = t
    log(f"simple: telegram {person.name}: {r['intent']} {({k: v for k, v in r.items() if k not in ('intent', 'ms', 'to_eva', 'complete')})}")
    if r["intent"] == "time":
        from core.util import ru_now
        return f"Сейчас {ru_now()}.", None, []
    try:
        out = run(r["intent"], r, person)
        return out + (([r["_show"]] if r.get("_show") else []),)
    except NotSimple as e:
        log(f"simple: {r['intent']}: {e} - to Claude")
        return None
