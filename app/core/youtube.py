"""YouTube on the TV (todo 3, 2026-12-05): «Ева, включи на ютубе ...» - found here, played by the TV's own
YouTube app (the music service starts it by DIAL, services/music/video.py youtube()).

Accounts: each family member links their own Google account by the standard sign-in for devices (OAuth 2.0
"TVs and Limited Input devices"): «Ева, привяжи мой ютуб» - she sends a code to the person's Telegram (or
says it), the person opens google.com/device on a phone and enters it. The account is then that person's -
by voice and in Telegram (keyed by the photolib person): «включи новое из моих подписок» plays from the
speaker's own subscriptions, a child's searches are strict-safe. Linking needs a sure voice (not guessed).
NOT the account of the TV's app: its home screen, its recommendations and history are of whoever is signed in
on the TV, whoever asked aloud (2026-12-12: the wife's «открой ютуб» showed her husband's). Neither DIAL nor
the Lounge API takes an account; it is added and switched in the app itself, by the TV's remote.

Setup (once, by the household): a Google Cloud project with the YouTube Data API v3 enabled and an OAuth
client of type "TVs and Limited Input devices"; YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET in secrets.env.
The consent screen published "In production" (unverified is fine for a family): in "Testing" Google drops
the refresh tokens after 7 days. YOUTUBE_API_KEY (optional) lets search work before anybody has linked.

Files: /var/lib/eva/youtube.json - {person key: {"name", "channel", "refresh", "at"}} (secrets: never shown);
/var/lib/eva/youtube-channels.json - {name as said: [channel id, its title]}: a channel is looked up once
(a search costs 100 units), its newest video then costs 2.
Free of the paid API: the local router's intents youtube_play / youtube_stop / youtube_link (core/simple.py);
the Data API's own quota is 10 000 units a day (a search costs 100, a feed of subscriptions ~60)."""
import difflib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from core.util import log, secrets

FILE = os.environ.get("EVA_YOUTUBE", "/var/lib/eva/youtube.json")
CHANNELS = os.environ.get("EVA_YOUTUBE_CHANNELS", "/var/lib/eva/youtube-channels.json")
SCOPE = "https://www.googleapis.com/auth/youtube.readonly"
API = "https://www.googleapis.com/youtube/v3/"
OAUTH = "https://oauth2.googleapis.com/"
SHORT_SEC = 70               # a video shorter than this is a Short: never picked unless asked for
CHANNEL_MATCH = 0.6          # query vs the found channel's title (difflib): «время прядко» 1.0, «дудь» / «вдудь» 0.89
SUBS_MAX = 60                # channels of the subscriptions looked at for «новое»
_lock = threading.Lock()
_tokens = {}                 # person key -> (access token, expires at)
_linking = {}                # person key -> the device flow running
_feed_cache = {}             # (person key, feed) -> (at, video)


class NotReady(Exception):
    """YouTube cannot do it now: the words are for the person."""


def _client():
    s = secrets()
    cid, sec = s.get("YOUTUBE_CLIENT_ID", "").strip(), s.get("YOUTUBE_CLIENT_SECRET", "").strip()
    if not cid or not sec:
        raise NotReady("YouTube ещё не настроен: нужен ключ приложения Google (YOUTUBE_CLIENT_ID в secrets.env).")
    return cid, sec


def _load():
    try:
        return json.load(open(FILE, encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(acc):
    tmp = FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(acc, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, FILE)


def key(person):
    """One account per person, the same by voice and in Telegram: the photolib person, else the voice."""
    if person.person_id:
        return f"p{person.person_id}"
    return person.profile or person.name


def accounts():
    """[{name, channel, at}] - who has linked what (no tokens)."""
    return [{"name": a.get("name"), "channel": a.get("channel"), "at": a.get("at")} for a in _load().values()]


def _post(url, fields):
    data = urllib.parse.urlencode(fields).encode()
    try:
        with urllib.request.urlopen(url, data=data, timeout=15) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except ValueError:
            return {"error": f"HTTP {e.code}"}


def _token(k):
    """A fresh access token of this person's account (refreshed when old)."""
    with _lock:
        t = _tokens.get(k)
        if t and t[1] - 60 > time.time():
            return t[0]
    acc = _load().get(k)
    if not acc:
        return None
    cid, sec = _client()
    r = _post(OAUTH + "token", {"client_id": cid, "client_secret": sec, "refresh_token": acc["refresh"],
                                "grant_type": "refresh_token"})
    if "access_token" not in r:
        log(f"youtube: token of {acc.get('name')}: {r.get('error')} {r.get('error_description', '')}")
        if r.get("error") == "invalid_grant":
            raise NotReady(f"Доступ к ютубу {acc.get('name') or ''} больше не действует - привяжи его заново.")
        return None
    with _lock:
        _tokens[k] = (r["access_token"], time.time() + int(r.get("expires_in", 3600)))
    return r["access_token"]


def _api(path, params, k=None):
    """A Data API call: with the person's account (k), else with the API key, else any linked account."""
    params = {kk: v for kk, v in params.items() if v is not None}
    headers = {}
    tok = _token(k) if k else None
    if not tok:
        api_key = secrets().get("YOUTUBE_API_KEY", "").strip()
        if api_key and not params.get("mine") and not params.get("myRating"):
            params["key"] = api_key
        else:
            for other in ([] if params.get("mine") or params.get("myRating") else list(_load())):
                tok = _token(other)
                if tok:
                    break
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    if not tok and "key" not in params:
        raise NotReady("Ютуб ещё ни к кому не привязан: скажи «Ева, привяжи мой ютуб».")
    req = urllib.request.Request(API + path + "?" + urllib.parse.urlencode(params, doseq=True), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        why = ""
        try:
            why = json.loads(e.read())["error"]["message"]
        except (ValueError, KeyError, TypeError):
            pass
        log(f"youtube api {path}: {e.code} {why}")
        if e.code == 403 and "quota" in why.lower():
            raise NotReady("Дневной лимит запросов к ютубу исчерпан, попробуй завтра.") from None
        raise


# ---- linking: OAuth 2.0 for devices ----
def link(person, send_code, tell):
    """Start linking this person's account. send_code(text) -> True when the code reached the person
    (their Telegram); else the code is in the answer. -> the answer now. The rest (polling Google) runs
    in a thread; tell(text) gets the outcome."""
    cid, sec = _client()
    k = key(person)
    if k in _linking and _linking[k] > time.time():
        return "Код для ютуба уже отправлен, он действует полчаса."
    r = _post(OAUTH + "device/code", {"client_id": cid, "scope": SCOPE})
    if "device_code" not in r:
        log(f"youtube link: {r}")
        return "Google не выдал код для привязки ютуба."
    url = r.get("verification_url") or r.get("verification_uri") or "https://www.google.com/device"
    _linking[k] = time.time() + int(r.get("expires_in", 1800))
    msg = (f"Чтобы привязать YouTube к твоему голосу: открой {url} и введи код {r['user_code']} "
           f"(действует {int(r.get('expires_in', 1800)) // 60} минут). Войди в тот аккаунт Google, "
           f"чей ютуб включать для тебя.")
    sent = send_code(msg)

    def poll():
        wait = int(r.get("interval", 5))
        try:
            while time.time() < _linking.get(k, 0):
                time.sleep(wait)
                t = _post(OAUTH + "token", {"client_id": cid, "client_secret": sec, "device_code": r["device_code"],
                                            "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
                err = t.get("error")
                if err == "authorization_pending":
                    continue
                if err == "slow_down":
                    wait += 5
                    continue
                if err:
                    log(f"youtube link {person.name}: {err}")
                    tell("Ютуб не привязан: " + ("доступ не разрешён." if err == "access_denied" else
                                                  "код истёк." if err == "expired_token" else err))
                    return
                with _lock:
                    _tokens[k] = (t["access_token"], time.time() + int(t.get("expires_in", 3600)))
                acc = _load()
                acc[k] = {"name": person.name, "refresh": t.get("refresh_token") or acc.get(k, {}).get("refresh"),
                          "at": time.strftime("%Y-%m-%d %H:%M")}
                try:
                    ch = _api("channels", {"part": "snippet", "mine": "true"}, k).get("items") or []
                    acc[k]["channel"] = ch[0]["snippet"]["title"] if ch else None
                except Exception as e:
                    log(f"youtube link: channel: {e}")
                _save(acc)
                log(f"youtube: linked {person.name}: {acc[k].get('channel')}")
                tell(f"Ютуб привязан к твоему голосу" + (f": канал «{acc[k]['channel']}»." if acc[k].get("channel") else "."))
                return
            tell("Ютуб не привязан: код истёк.")
        except Exception as e:
            log(f"youtube link {person.name}: {e!r}")
        finally:
            _linking.pop(k, None)
    threading.Thread(target=poll, daemon=True, name="youtube-link").start()
    if sent:
        return "Отправила код для ютуба тебе в Телеграм."
    if person.channel != "voice":
        return msg
    code = ", тире, ".join(" ".join(part) for part in r["user_code"].split("-"))      # letter by letter, aloud
    return f"Открой на телефоне google.com/device и введи код: {code}. Он действует полчаса."


def unlink(person):
    acc = _load()
    a = acc.pop(key(person), None)
    if not a:
        return "К твоему голосу ютуб не привязан."
    _save(acc)
    _tokens.pop(key(person), None)
    if a.get("refresh"):
        try:
            _post(OAUTH + "revoke", {"token": a["refresh"]})
        except OSError:
            pass
    return "Отвязала ютуб от твоего голоса."


# ---- what to play ----
def _durations(ids, k):
    """{video id: (seconds, live/upcoming?, title, channel)} by videos.list (1 unit per 50)."""
    out = {}
    for i in range(0, len(ids), 50):
        r = _api("videos", {"part": "contentDetails,snippet", "id": ",".join(ids[i:i + 50]), "maxResults": 50}, k)
        for it in r.get("items") or []:
            m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", it["contentDetails"].get("duration") or "")
            sec = sum(int(x or 0) * f for x, f in zip(m.groups(), (86400, 3600, 60, 1))) if m else 0
            sn = it["snippet"]
            out[it["id"]] = (sec, sn.get("liveBroadcastContent") not in (None, "none"), sn.get("title"), sn.get("channelTitle"))
    return out


def _pick(ids, k, shorts=False):
    """The first watchable of these videos: no Short (unless asked), nothing upcoming."""
    info = _durations(ids, k)
    for v in ids:
        if v in info and (shorts or info[v][0] >= SHORT_SEC) and not info[v][1]:
            return {"v": v, "title": info[v][2], "channel": info[v][3]}
    return None


def search(q, k=None, child=False, order=None):
    """YouTube's own search with the query the router wrote (todo 3, 2026-12-05: the router turns the spoken
    request into what a person would type there). order: None (relevance), "date" (the newest), "views"."""
    shorts = bool(re.search(r"шортс|shorts", q, re.I))
    if order == "date":
        v = _newest_of_channel(q, k, child)
        if v:
            return v
    p = {"part": "snippet", "q": q, "type": "video", "maxResults": 10, "relevanceLanguage": "ru",
         "safeSearch": "strict" if child else "moderate"}
    if order in ("date", "views"):
        p["order"] = {"date": "date", "views": "viewCount"}[order]
    r = _api("search", p, k)
    ids = [it["id"]["videoId"] for it in r.get("items") or [] if it.get("id", {}).get("videoId")]
    return _pick(ids, k, shorts) if ids else None


def subscriptions_new(k):
    """The newest video of the person's subscriptions (a channel's uploads: its "UU" playlist, 1 unit)."""
    hit = _feed_cache.get((k, "subs"))
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    chans, page = [], None
    while len(chans) < SUBS_MAX:
        r = _api("subscriptions", {"part": "snippet", "mine": "true", "maxResults": 50, "order": "relevance",
                                   "pageToken": page}, k)
        chans += [it["snippet"]["resourceId"]["channelId"] for it in r.get("items") or []]
        page = r.get("nextPageToken")
        if not page:
            break
    if not chans:
        return None

    def newest(ch):
        try:
            r = _api("playlistItems", {"part": "contentDetails", "playlistId": "UU" + ch[2:], "maxResults": 3}, k)
            return [(it["contentDetails"].get("videoPublishedAt") or "", it["contentDetails"]["videoId"])
                    for it in r.get("items") or []]
        except Exception:
            return []
    with ThreadPoolExecutor(8) as ex:
        vids = sorted((x for lst in ex.map(newest, chans[:SUBS_MAX]) for x in lst), reverse=True)
    v = _pick([v for _, v in vids[:50]], k)
    _feed_cache[(k, "subs")] = (time.time(), v)
    return v


def _channel(name, k):
    """A channel by its name as said -> (id, title) or None; remembered, a search is 100 units."""
    n = _norm(name)
    try:
        known = json.load(open(CHANNELS, encoding="utf-8"))
    except (OSError, ValueError):
        known = {}
    if n in known:
        return tuple(known[n])
    r = _api("search", {"part": "snippet", "q": name, "type": "channel", "maxResults": 1, "relevanceLanguage": "ru"}, k)
    it = (r.get("items") or [None])[0]
    if not it:
        return None
    known[n] = [it["snippet"]["channelId"], it["snippet"]["title"]]
    with _lock:
        tmp = CHANNELS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(known, f, ensure_ascii=False, indent=1)
        os.replace(tmp, CHANNELS)
    return tuple(known[n])


def _newest_of_channel(q, k=None, child=False):
    """«последний выпуск <канал>» (2026-12-05): when the query is a channel's name (its title close to it),
    the channel's newest watchable video - its uploads ("UU" playlist, newest first, 1 unit), no Short,
    nothing upcoming; a child's through the strict-safe search. Not a channel -> None: the plain newest search.
    A search sorted by date alone gives whatever was uploaded last with the words - re-uploads, clips."""
    ch = _channel(q, k)
    if not ch or difflib.SequenceMatcher(None, _norm(q), _norm(ch[1])).ratio() < CHANNEL_MATCH:
        return None
    if child:
        r = _api("search", {"part": "snippet", "channelId": ch[0], "type": "video", "order": "date", "maxResults": 10,
                            "safeSearch": "strict"}, k)
        ids = [it["id"]["videoId"] for it in r.get("items") or [] if it.get("id", {}).get("videoId")]
    else:
        r = _api("playlistItems", {"part": "contentDetails", "playlistId": "UU" + ch[0][2:], "maxResults": 10}, k)
        ids = [it["contentDetails"]["videoId"] for it in r.get("items") or []]
    return _pick(ids, k) if ids else None


def liked(k):
    r = _api("videos", {"part": "id", "myRating": "like", "maxResults": 20}, k)
    ids = [it["id"] for it in r.get("items") or []]
    return _pick(ids, k, shorts=True) if ids else None


def _norm(s):
    return re.sub(r"[^\w]+", " ", (s or "").lower().replace("ё", "е")).strip()


def playlist(k, name):
    """The person's own playlist by its name: (playlist id, its first video, title)."""
    r = _api("playlists", {"part": "snippet", "mine": "true", "maxResults": 50}, k)
    items = r.get("items") or []
    if not items:
        return None
    want = set(_norm(name).split())
    best = max(items, key=lambda it: len(want & set(_norm(it["snippet"]["title"]).split())))
    if want and not want & set(_norm(best["snippet"]["title"]).split()):
        return None
    first = _api("playlistItems", {"part": "contentDetails", "playlistId": best["id"], "maxResults": 1}, k)
    v = ((first.get("items") or [{}])[0].get("contentDetails") or {}).get("videoId")
    return {"list": best["id"], "v": v, "title": best["snippet"]["title"], "channel": None}


def _music_get(path):
    import music
    return music._get(path, 40)


def play(feed, query, person, order=None):
    """-> (answer for the person, the result for the history). feed: search | subscriptions | liked | playlist;
    a search's order: None, "date", "views"."""
    k = key(person) if person.known else None
    has = bool(k and k in _load())
    query = (query or "").strip()
    child = bool(person.known and person.may("known") and not person.may("adult"))
    if feed in ("subscriptions", "liked", "playlist"):
        if not person.known:
            raise NotReady("Не узнала голос: свои подписки и плейлисты включаю по голосу.")
        if not has:
            raise NotReady("К твоему голосу ютуб не привязан: скажи «Ева, привяжи мой ютуб».")
        v = subscriptions_new(k) if feed == "subscriptions" else liked(k) if feed == "liked" else playlist(k, query)
        if not v:
            raise NotReady({"subscriptions": "В подписках не нашла новых видео.", "liked": "Понравившихся видео нет.",
                            "playlist": f"Не нашла плейлист «{query}»."}[feed])
    else:
        if not query:
            # «включи ютуб»: the app itself, its own home screen
            _music_get("/dlna/youtube")
            return "Открыла ютуб на телевизоре.", "YouTube открыт на телевизоре (главная)"
        v = search(query, k if has else None, child, order)
        if not v:
            raise NotReady(f"На ютубе не нашла «{query}».")
    q = {"v": v.get("v"), "list": v.get("list"), "title": v.get("title")}
    _music_get("/dlna/youtube?" + urllib.parse.urlencode({kk: x for kk, x in q.items() if x}))
    what = f"«{v.get('title')}»" + (f" ({v['channel']})" if v.get("channel") else "")
    log(f"youtube: {person.name or 'unknown'} {feed} {query!r} {order or ''} -> {v}")
    return f"Включила на телевизоре: {what}.", f"YouTube на телевизоре: {what}"


def stop():
    r = _music_get("/dlna/youtube/stop")
    return "Закрыла ютуб." if r.get("ok") else "Телевизор не закрыл ютуб."
