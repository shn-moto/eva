"""Skill "фото": the family photo archive in photolib (~150k photos) - search
by description, people and dates, a period as a feed, what a photo on the screen
is. Results go to the TV (voice) or as an album (Telegram)."""
import base64
import json
import time

import photolib
from core import screen, skills
from core.skills import Result, Skill, Tool


def _d(iso):
    return f"{iso[8:10]}.{iso[5:7]}.{iso[:4]}" if iso and len(iso) >= 10 else ""


def _people(names):
    """names -> (person_ids, error text)"""
    ids = []
    for n in names or []:
        hits = photolib.find(n)
        if not hits:
            return None, f"В семье нет человека «{n}»."
        ids.append(hits[0])
    return ids, None


FIRST = 11                     # the first page on the TV (and more than a Telegram album of 10)


SHOWN = {}                     # (channel, person) -> image ids of the last presentation, by number


def remember(person, items):
    """What was shown last on this channel: «третье фото» in Telegram means the
    album, not the TV (the TV is screen.state)."""
    SHOWN[(person.channel, person.person_id)] = [it["id"] for it in items]


def with_meta(text, items):
    """The facts about the first photos go to Eva as JSON (who is on them,
    when, where, camera) - she knows what she shows without looking; the
    people go into the captions too (Telegram)."""
    ms = photolib.metas([it["id"] for it in items[:FIRST]])
    for it, m in zip(items, ms):
        if m.get("people"):
            it["people"] = m["people"]
        if m.get("gps"):
            it["gps"] = m["gps"]
    lines = "\n".join(json.dumps(dict(m, n=k + 1), ensure_ascii=False) for k, m in enumerate(ms))
    return f"{text}\nПервые {len(ms)} (n - номер на экране / в альбоме), метаданные из архива:\n{lines}"


def _span(photos):
    dates = sorted(p["photo_date"][:10] for p in photos if p.get("photo_date"))
    if not dates:
        return "даты не известны"
    return _d(dates[0]) if dates[0] == dates[-1] else f"с {_d(dates[0])} по {_d(dates[-1])}"


def search(args, person):
    ids, err = _people(args.get("people"))
    if err:
        return err
    query = (args.get("query") or "").strip()
    area, where = None, ""
    if args.get("place"):
        area, where = photolib.geocode(args["place"], float(args.get("radius_km") or 20))
        if not area:
            return f"Не нашла на карте место «{args['place']}»."
    if not query and not ids and not args.get("date_from") and not area:
        return "Нужно хоть что-то: описание, люди, даты или место."
    try:
        photos, total = photolib.search(query, ids, args.get("date_from"), args.get("date_to"), area)
    except OSError as e:
        return f"Фотоархив недоступен: {e}"
    if not photos:
        return "Ничего не нашлось."
    persons, _ = photolib.tree()
    who = ", ".join(persons[i]["name"] for i in ids or [] if i in persons)
    title = (args.get("title") or "").strip() or " · ".join(x for x in (who, args.get("place")) if x) or query or "фото"
    return _present(photos, total, bool(query), title, person,
                    f"{where}, в радиусе {args.get('radius_km') or 20} км" if where else "")


def _present(photos, total, ranked, title, person, where=""):
    """Found photos -> on the TV / a Telegram album, and the text for Eva with the first ones' metadata."""
    items = [{"id": p["image_id"], "caption": _d(p.get("photo_date") or "")} for p in photos]
    places = sorted({photolib.place(p) for p in photos[:12]} - {None})
    if ranked:   # a ranking has no "found": the top is shown, the tail gets weaker
        count = f"Показала {len(items)} самых похожих фото «{title}» (первые - лучшие, дальше бывают промахи)"
    else:
        count = f"Показала {len(items)} фото «{title}» из {total}, по порядку, равномерно по времени"
    text = (f"{count}, {_span(photos)}"
            + (f"; место: {where} (фото без координат сюда не попадают)" if where else "")
            + (f"; координаты первых: {'; '.join(places[:4])}" if places and not where else "") + ".")
    remember(person, items)
    return Result(with_meta(text, items), {"kind": "photos", "title": title, "items": items})


ASKED = {}                     # (channel, person) -> (ts, photolib assistant's history, its last filters)
ASK_KEEP = 300                 # s: a follow-up within it may refine the last search («а теперь только зимой»)
# with the last search's state its assistant otherwise only adds to it; asked so, it clears for a new request
# and changes one filter for a refinement (checked twice on 5 phrases, 2026-12-08)
NEW_OR_MORE = ("[Сначала реши: это новая просьба или уточнение текущего поиска (CURRENT SEARCH STATE)? Новая - первым "
               "действием clear_filters, потом все её фильтры. Уточнение - без clear_filters, только то, что меняется.] ")


def _telegram_id(person):
    """The asker as photolib knows them (its assistant reads «мои дети», «я» from the user's family)."""
    if person.telegram_id:
        return person.telegram_id
    if person.person_id:
        try:
            u = next((u for u in photolib.users() if u.get("person_id") == person.person_id and u.get("telegram_id")), None)
            return u and u["telegram_id"]
        except OSError:
            pass
    return None


PLACE = ("area", "place", "place_albums")
FACES = ("person_ids", "person_mode")
# photolib's confidence of the best photo. 15 descriptions x 4 people (2026-12-31, preliminary): a real find .3-.95,
# nothing of the kind with that person .1-.2; without a person nonsense reaches .40, what is there .52-.97
WEAK, STRONG = 0.25, 0.5
EXTRA = 6                      # photos by the description alone put before the weak ones by the face


def _sure(p):
    return p.get("confidence") or 0


def _looser(f):
    """The searches to try when nothing fits all the filters, and what to say about each: (what she says, filters).
    «Найди моё фото с салютом» found nothing (2026-12-31): the man on the roof under the fireworks was
    somebody else's silhouette (a person is found by a recognised face only), his own photos were taken by day."""
    def without(*keys):
        return {k: v for k, v in f.items() if k not in keys}
    who, where = bool(f.get("person_ids")), bool(f.get("area"))
    if who:
        yield "По лицу не нашла, показываю похожие - кто на них, не знаю.", without(*FACES)
    if where:
        yield ("Ни по лицу, ни по месту не нашла, показываю просто похожие." if who else
               "На этом месте не нашла, показываю похожие отовсюду."), without(*FACES, *PLACE)
    if who and (where or f.get("date_from") or f.get("date_to")):
        yield "Именно такого не нашла, показываю остальное.", without("query", "said")


def _find(f):
    """photolib.search_by, and with a description that found nothing (or only weak photos of the person) - again
    with fewer filters. -> (photos, total, the filters used; "note" among them = what was not kept to)"""
    photos, total = photolib.search_by(f)
    if not f.get("query") or (photos and not (f.get("person_ids") and max(map(_sure, photos)) < WEAK)):
        return photos, total, f
    for note, g in _looser(f):
        more, n = photolib.search_by(g)
        good = [p for p in more if _sure(p) >= STRONG]
        if not photos:
            if good and f.get("person_ids") and (f.get("date_from") or f.get("date_to")):
                own, _ = photolib.search_by({k: v for k, v in f.items() if k not in ("query", "said")})
                if own:                # the days are named: the person's own photos of them are wanted too
                    ids = {p["image_id"] for p in own}
                    photos = [p for p in good if p["image_id"] not in ids][:EXTRA] + own
                    return photos, len(photos), dict(f, note="Сначала похожие, кто на них, не знаю, а потом фото с лицом за те же дни.")
            if good or (more and not g.get("query")):
                return more, n, dict(g, note=note)
            continue
        if good:                       # the weak ones stay: they may be what was asked
            good = good[:EXTRA]
            ids = {p["image_id"] for p in good}
            photos = good + [p for p in photos if p["image_id"] not in ids]
            f = dict(f, note="Сначала похожие по описанию, лица на них я не узнала, потом найденные по лицу.")
        return photos, len(photos), f
    return photos, total, f


def ask(text, person):
    """A photo search in plain words, without Eva's Claude: the phrase goes to photolib's own AI search
    (its search page's assistant) as said, its filters are applied and the photos shown. The local router
    only recognises that it is a photo search (user, 2026-12-08). -> (Result | str, the filters used); nothing found -
    the search is repeated with fewer filters (_find), and "note" among them says so.
    New search or a refinement of the last one is photolib's assistant's call (NEW_OR_MORE): by time alone
    «я с Лизой на мотоцикле» 70 s after «недавние фото с соревнований» kept the last month and found 3 photos
    at a table (2026-12-08 21:29); the 4B router flagged new requests as refinements too."""
    key = (person.channel, person.person_id or person.name)
    ts, hist, last = ASKED.get(key) or (0, [], {})
    if time.time() - ts > ASK_KEEP:
        hist, last = [], {}
    state = {k: last.get(k) for k in ("query", "date_from", "date_to", "person_ids", "tag_ids", "exclude_tag_ids", "formats")
             if last.get(k)}
    if last.get("area"):
        state["geo_bounds"] = last["area"]
    try:
        out = photolib.ai_search((NEW_OR_MORE + text) if state else text, _telegram_id(person), hist[-6:], state)
    except OSError as e:
        return f"Поиск фотоархива недоступен: {e}", {}
    f = photolib.search_filters(out.get("actions"))
    if last and not any(a.get("type") == "clear_filters" for a in out.get("actions") or []):
        f = dict({k: v for k, v in last.items() if k not in f}, **f)      # a refinement keeps what it did not change
    hist = (out.get("conversation_history") or hist + [{"role": "user", "content": text},
                                                      {"role": "assistant", "content": out.get("message") or ""}])
    ASKED[key] = (time.time(), hist, f)
    if not any(f.get(k) for k in ("query", "person_ids", "date_from", "date_to", "area", "tag_ids", "formats")):
        return (out.get("message") or "Не поняла, какие фото искать."), f
    try:
        photos, total, f = _find(f)          # ASKED keeps the filters asked for: a refinement goes from them
    except OSError as e:
        return f"Фотоархив недоступен: {e}", f
    if not photos:
        return "Ничего не нашлось" + (f" ({out['message']})" if out.get("message") else "") + ".", f
    persons, _ = photolib.tree()
    who = ", ".join(persons[i]["name"] for i in f.get("person_ids") or [] if i in persons)
    title = " · ".join(x for x in (who, f.get("place"), f.get("said")) if x) or "фото"
    res = _present(photos, total, bool(f.get("query")), title[:60], person)
    if f.get("note"):
        res.text = f"{f['note']} {res.text}"
    return res, f


def feed(args, person):
    try:
        photos, total = photolib.timeline(args["date_from"], args["date_to"])
    except OSError as e:
        return f"Фотоархив недоступен: {e}"
    if not photos:
        return "За этот период фото нет."
    items = [{"id": p["image_id"], "caption": _d(p["photo_date"])} for p in photos]
    title = f"{_d(args['date_from'])} - {_d(args['date_to'])}"
    remember(person, items)
    return Result(with_meta(f"Показала ленту: {len(items)} фото из {total} за период, по порядку, {_span(photos)}.", items),
                  {"kind": "photos", "title": title, "items": items})


def like(args, person):
    """Photos that look like one on the screen."""
    image_id = _which(args, person)
    if not image_id:
        return "Не понятно, на какое фото похожие: назови номер на экране."
    try:
        photos = photolib.similar(image_id)
    except OSError as e:
        return f"Фотоархив недоступен: {e}"
    if not photos:
        return "Похожих не нашлось."
    items = [{"id": image_id, "caption": "это фото"}] + [
        {"id": p["image_id"], "caption": _d(p.get("photo_date") or "")} for p in photos]
    remember(person, items)
    return Result(with_meta(f"Показала {len(photos)} фото, похожих на #{image_id} (первым - оно само), {_span(photos)}.", items),
                  {"kind": "photos", "title": "похожие фото", "items": items})


def index(args, person):
    """photolib's full indexing chain (admin page "Index All")."""
    action = args.get("action", "status")
    st = photolib.indexing(action)
    if st.get("error"):
        return f"Не получилось ({action}): {st['error']}"
    if not st.get("running"):
        if action == "start":
            return "Индексация не запустилась, photolib не сообщил почему."
        done = f", закончилась {st['finished_at'][:16].replace('T', ' ')}" if st.get("finished_at") else ""
        return f"Индексация сейчас не идёт{done}" + (f"; ошибка: {st['error']}" if st.get("error") else "") + "."
    sub = st.get("sub_progress") or {}
    pct = sub.get("percentage")
    eta = sub.get("eta_seconds")
    parts = [("Запустила" if action == "start" else "Идёт") + " полную индексацию в photolib",
             "очередь: " + ", ".join(st.get("queue") or []),
             "сейчас: " + str(st.get("current_task")) + (f" ({pct}%)" if pct is not None else "")
             + (f", осталось ~{int(eta // 60)} мин" if eta else "")]
    if st.get("completed"):
        parts.append("готово: " + ", ".join(st["completed"]))
    if action == "stop":
        parts[0] = "Остановка запрошена: текущая задача доработает, остальные отменены"
    return "; ".join(parts) + "."


def docs(args, person):
    """Photographed documents (passports, IDs, certificates): hidden in the
    archive, for adults at home only."""
    ids, err = _people(args.get("people"))
    if err:
        return err
    try:
        photos, total = photolib.documents((args.get("query") or "").strip(), ids)
    except OSError as e:
        return f"Фотоархив недоступен: {e}"
    if not photos:
        return "Таких документов в архиве не нашлось."
    items = [{"id": p["image_id"], "caption": _d(p.get("photo_date") or "")} for p in photos]
    remember(person, items)
    return Result(with_meta(f"Нашла {total} фото документов, показала {len(items)}. Текст на них не распознан: "
                            f"чтобы прочитать номер или данные - посмотри фото (photo_look с id, detail=true).",
                            items), {"kind": "photos", "title": args.get("title") or "документы", "items": items})


def _which(args, person):
    """The photo meant: an id from the metadata, or number n of what was shown
    last on this channel (the TV for the voice, the album for Telegram)."""
    if args.get("id"):
        return int(args["id"])
    n = args.get("n")
    n = int(n) if isinstance(n, (int, float)) else None
    if person.channel == "voice":
        return screen.item(n)
    ids = SHOWN.get((person.channel, person.person_id)) or []
    return ids[n - 1] if n and 1 <= n <= len(ids) else None


def info(args, person):
    image_id = _which(args, person)
    if not image_id:
        return "Не понятно, какое фото: назови номер на экране."
    m = photolib.meta(image_id)
    return Result("Метаданные фото из архива (gps - назови место, если узнаёшь): "
                  + json.dumps(m, ensure_ascii=False), show=_pin(image_id, person))


def _pin(image_id, person):
    """Asked about the slide on the TV: it stays there, as a photo view (the
    slideshow had held it while she answered)."""
    import slideshow
    h = slideshow.held_photo()
    if person.channel != "voice" or not h or h.get("id") != image_id:
        return None
    slideshow.release_held()
    return {"kind": "photo", "id": image_id, "caption": h.get("title", "")}


def look(args, person):
    """The photo itself for her eyes (like photolib's photo assistant): a
    preview of 800 px, or the full 2000 px when details matter."""
    image_id = _which(args, person)
    if not image_id:
        return "Не понятно, какое фото: назови номер на экране."
    pin = _pin(image_id, person)
    jpeg = photolib.image(image_id, size=0 if args.get("detail") else 800)
    m = photolib.meta(image_id)
    data = base64.b64encode(jpeg).decode("ascii")
    try:      # the history keeps a 512 px copy: she remembers she really saw it
        skills.HISTORY_IMAGES[data] = base64.b64encode(photolib.image(image_id, size=512)).decode("ascii")
    except OSError:
        pass
    return Result("", show=pin, blocks=[
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}},
        {"type": "text", "text": "Это фото #" + str(image_id) + ". Метаданные из архива: "
                                 + json.dumps(m, ensure_ascii=False)}])


PROMPT = """## Photo archive

The family archive in photolib holds ~150 thousand photos. Search results come with
the metadata of the first photos (who, when, where) - answer from it without
opening the picture; photo_look only when asked to describe or read the picture
itself. What is found appears on the TV (in Telegram - as an album): say what you
found in one or two sentences, never list photos one by one.
Who is on a photo: people - tagged in the archive. faces_like - faces not yet tagged
but similar to tagged ones (similarity and how many photos matched): 0.7+ with
several matches - almost surely them, say so («это Соня»); 0.6-0.7 - «похоже, это
…». Trust the archive's faces over your own impression of the picture: sisters look
alike, and by eye you mixed them up."""

# the rules of photolib's own search assistant (its /ai/search-assistant prompt)
CLIP = ("what is on the photo - a CLIP prompt IN ENGLISH, 5-15 words, only what the camera sees: objects, "
        "colours, setting, light («sandy sea beach with waves», «birthday cake with lit candles», "
        "«child riding a bicycle in a park»). No names (people go to people; say «a child», «a woman»), "
        "no place names (the place goes to place), no dates. A spot inside a city (quarry, lake, park) - "
        "place = the city + a short view description: «rocky stone quarry pit».")
_PEOPLE = {"type": "array", "items": {"type": "string"}, "description": "names of people, all must be on the photo"}
_DATE = {"type": "string", "description": "YYYY-MM-DD"}

SKILL = Skill(
    name="photos",
    summary="семейный фотоархив: поиск, лента за период, что на фото",
    prompt=PROMPT,
    tools=[Tool(
        name="photo_search",
        description=("Find photos in the family archive and show them: by what is in the picture (query), by "
                     "people, by dates, by where taken (place + radius_km). Any combination; without query - "
                     "just photos of these people / these dates, in order."),
        schema={"type": "object", "additionalProperties": False,
                "properties": {"query": {"type": "string", "description": CLIP},
                               "people": _PEOPLE, "date_from": _DATE, "date_to": _DATE,
                               "place": {"type": "string", "description": "where taken: a city, resort, country - «Устка», «Краков», «Черногория»"},
                               "radius_km": {"type": "number", "description": ("radius around the place, km: village ~3-5, city ~10-15, region/coast ~50-150, country - "
                                                                               "by its size")},
                               "title": {"type": "string", "description": "caption over the photos on screen, in Russian, 2-4 words: «Соня на море»"}}},
        handler=search,
        needs="search.text",
    ), Tool(
        name="show_feed",
        description=("Show a feed of photos for a period in order (bursts thinned), up to 66, spread evenly. "
                     "For «что было в июле», «покажи прошлое лето»."),
        schema={"type": "object", "additionalProperties": False, "required": ["date_from", "date_to"],
                "properties": {"date_from": _DATE, "date_to": _DATE}},
        handler=feed,
        needs="photos.view",
    ), Tool(
        name="similar_photos",
        description=("Show photos similar to photo number n on screen (or the one open now): the same scene, "
                     "place, event."),
        schema={"type": "object", "additionalProperties": False,
                "properties": {"n": {"type": "integer", "description": "photo number on screen / in the album"},
                               "id": {"type": "integer", "description": "photo id from the metadata (instead of n)"}}},
        handler=like,
        needs="search.image",
    ), Tool(
        name="photo_indexing",
        description=("Photo archive indexing in photolib (the full chain, like the admin button: all CLIP "
                     "models, faces, pHash, cache): start («запусти индексацию»), status, stop. It takes hours "
                     "and loads the server."),
        schema={"type": "object", "additionalProperties": False, "required": ["action"],
                "properties": {"action": {"type": "string", "enum": ["start", "status", "stop"]}}},
        handler=index,
        needs="admin",
    ), Tool(
        name="document_search",
        description=("Find photographed documents (passport, ID card, certificate, policy, statements) in the "
                     "hidden part of the archive. query - how the document looks, in English («Polish ID "
                     "card», «passport page», «birth certificate»), people - whose. Read numbers and text by "
                     "looking at the photo (photo_look by id, detail=true)."),
        schema={"type": "object", "additionalProperties": False,
                "properties": {"query": {"type": "string"}, "people": _PEOPLE,
                               "title": {"type": "string", "description": "caption on screen, in Russian"}}},
        handler=docs,
        needs="private",
    ), Tool(
        name="photo_look",
        description=("Look at the photo itself (picture + metadata): what is on it, what happens, details, "
                     "text. n - number on screen; without n - the one open now. detail=true - full size (small "
                     "details, text). Only when asked to read or describe the picture: who, when and where are "
                     "already in the search result's metadata."),
        schema={"type": "object", "additionalProperties": False,
                "properties": {"n": {"type": "integer", "description": "photo number on screen / in the album"},
                               "id": {"type": "integer", "description": "photo id from the metadata (instead of n)"},
                               "detail": {"type": "boolean"}}},
        handler=look,
        needs="photos.view",
    ), Tool(
        name="photo_info",
        description=("About a photo: when taken, who is on it, where (coordinates), archive folder. n - number "
                     "on screen; without n - the one open now."),
        schema={"type": "object", "additionalProperties": False,
                "properties": {"n": {"type": "integer", "description": "photo number on screen / in the album"},
                               "id": {"type": "integer", "description": "photo id from the metadata (instead of n)"}}},
        handler=info,
        needs="photos.view",
    )],
)
