"""The first stage for every phrase: a local model (llama.cpp on the GPU of
shn-linux) decides whether it is meant for Eva at all and, if it is, whether
it is a simple command from the catalog below - those are done locally and
never reach Claude. Only "claude" goes on to the paid model.

Why: a three-word music command cost $0.16 (26k tokens of persona, 25 tool
specs and history, cache cold) and the morning's «включи музыку» + «стоп»
24 cents (2026-11-23). The router answers in ~0.2 s on the GPU.

The output is JSON held to SCHEMA by llama.cpp's grammar, so a small model
cannot answer in prose. On any failure route() returns None and the caller
falls back to the old way (gate + Claude).
"""
import http.client
import json
import os
import socket
import threading
import time
import urllib.parse
import urllib.request

from core import profile
from core.util import log

URL = profile.service("router")
TIMEOUT = profile.tune("router.timeout", 3.0)
# a background call (the slideshow's themes) waits this long after the last voice phrase
BG_QUIET = profile.tune("router.background_quiet", 10.0)

# The server has one slot (-np 1): a 1500-token background answer held it for tens of
# seconds and a voice command behind it timed out at 3 s (2026-12-04 19:19). A voice
# phrase cuts the background call (streamed, so llama.cpp stops on the dropped
# connection) and the background call is redone once the voice is quiet.
_BG_LOCK = threading.Lock()
_BG = {"conn": None, "cut": False}
_LAST_VOICE = [0.0]


def preempt():
    """The voice needs the slot now: drop the running background generation."""
    _LAST_VOICE[0] = time.time()
    conn = _BG["conn"]
    if conn is None:
        return
    _BG["cut"] = True
    try:
        conn.sock.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass


def background(body, timeout=120.0, tries=5):
    """A long, unhurried call to the router's model that yields to the voice.
    -> the answer's content, or None on failure / after `tries` cuts."""
    u = urllib.parse.urlsplit(URL)
    with _BG_LOCK:
        for _ in range(tries):
            while time.time() - _LAST_VOICE[0] < BG_QUIET:
                time.sleep(0.5)
            _BG["cut"] = False
            conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
            parts = []
            try:
                conn.connect()
                _BG["conn"] = conn
                if _BG["cut"]:
                    raise ConnectionAbortedError("cut before the request")
                conn.request("POST", u.path, json.dumps(dict(body, stream=True)),
                             {"Content-Type": "application/json"})
                r = conn.getresponse()
                if r.status != 200:
                    raise RuntimeError(f"HTTP {r.status}")
                for line in r:
                    if _BG["cut"]:
                        raise ConnectionAbortedError("cut")
                    line = line.strip()
                    if not line.startswith(b"data:"):
                        continue
                    data = line[5:].strip()
                    if data == b"[DONE]":
                        break
                    ch = json.loads(data)["choices"][0]
                    parts.append((ch.get("delta") or {}).get("content") or "")
                    if ch.get("finish_reason"):
                        break
                if _BG["cut"]:
                    raise ConnectionAbortedError("cut")
                return "".join(parts)
            except Exception as e:
                if not _BG["cut"]:
                    log("router background error:", e)
                    return None
                log("router: background call yielded to a voice phrase, redone later")
            finally:
                _BG["conn"] = None
                conn.close()
    return None

# intent -> what it needs in args. "claude": anything that needs thinking,
# facts, memory, photos, money, people, conversation.
INTENTS = {
    "ignore": "фраза не Еве: люди говорят между собой, телевизор, обрывок без обращения",
    "unclear": "обращаются к Еве, но фраза бессмысленная или обрезанная (ошибка распознавания)",
    "ack": "ТОЛЬКО реакция без какой-либо просьбы: хорошо, отлично, спасибо, понятно, ладно, ок (если после 'хорошо' идёт просьба - это та просьба)",
    "claude": "всё остальное: вопросы, разговор, сказки, вопросы про одно показанное фото, поиск, память, люди, деньги, дом, сообщения",
    "music_play": "включить музыку: args.query - что искать (исполнитель/песня/жанр, понятное название), args.kind - track (одна песня), selection (подборка, жанр, исполнитель без песни), album. Если непонятно, что включить, или нужен контекст ('такую же', 'как сейчас играла') - claude",
    "music_stop": "выключить музыку совсем (и будильник: он играет музыкой)",
    "music_pause": "пауза",
    "music_resume": "продолжить после паузы",
    "music_next": "следующий трек",
    "music_prev": "предыдущий трек",
    "what_playing": "что сейчас играет",
    "volume_up": "громче",
    "volume_down": "тише",
    "volume_set": "громкость на N процентов: args.level 0-100",
    "screen_next": "на экране дальше / следующая страница / пролистай",
    "screen_prev": "на экране назад / предыдущая страница",
    "screen_open": "открыть / включить номер N на экране (фото, папку или фильм медиатеки): args.n",
    "screen_back": "из открытого фото назад к сетке; в медиатеке - на папку выше",
    "library_find": "найти в своей медиатеке фильм, мультик, сериал или музыку по названию: args.query - название как сказано, args.lib - video или music",
    "library_open": "открыть свою медиатеку на экране: args.lib - video (видеотека, фильмы, мультики, кино, сериалы) или music (своя музыка, музыкальная медиатека)",
    "video_control": "фильм на телевизоре (идёт видео, не музыка): args.action - pause, resume, stop, next (следующая серия), previous",
    "screen_close": "убрать всё с экрана, вернуться к лицу / на главный экран",
    "avatar": "сменить её вид (аватар, лицо) на экране: args.mode - ascii (лицо из символов, символьное лицо, символы), image (аниме лицо, картинка), eq (эквалайзер, без лица), live2d (живая модель)",
    "panel": "показать/скрыть панель на экране: args.panel - chat (окно чата) или stats (панель статуса: её собственные траты на API, токены), args.show true/false. Семейные расходы, деньги, траты по месяцам - это claude",
    "time": "который час / какое сегодня число / день недели",
    "device_wake": "включить (разбудить) компьютер: args.query - какой, как сказано (комп, компьютер, пк, ноутбук)",
    "vacuum": "робот-пылесос (его зовут Максим): args.action - start (убери, пропылесось, запусти пылесос, продолжи уборку), pause (пауза), stop (останови), home (на базу, домой, на зарядку), status (что делает, сколько заряда, закончил ли), locate (найди пылесос, где пылесос - он подаст голос); args.query - что убрать, только если сказано: комната («пропылесось в зале» - зал) или место целиком («вокруг стола в зале», «под диваном»)",
    "weather": "погода дома: args.day - today (сейчас, сегодня, без уточнения), tomorrow, week (на неделю, на выходные, на несколько дней). Погода в другом городе или совет (брать ли зонт в поездку) - claude",
    "alarm_set": "будильник ОДИН раз (поставь будильник, разбуди меня): args.time - ЧЧ:ММ в 24 часа («в семь вечера» 19:00, «в три» 03:00), args.day - tomorrow, если сказано «завтра». Каждый день, по будням, с музыкой - claude",
    "remind": "напомнить ОДИН раз тому, кто просит: args.query - о чём (без слова напомни и без времени), args.minutes - через сколько минут (через час 60, через полчаса 30) ИЛИ args.time - ЧЧ:ММ, args.day - tomorrow, если завтра. Напомнить другому человеку или повторять - claude",
    "timer": "таймер, засеки время: args.minutes",
    "calendar_day": "что запланировано в календаре (будильники, напоминания, дела, дни рождения): args.day - today, tomorrow (без уточнения - tomorrow), week",
    "power": "электричество дома: сколько потребляем сейчас, за сегодня, за месяц, сколько стоит. Про одно устройство, за прошлый период, график - claude",
    "photo_search": "найти / показать фотографии из семейного фотоархива по любому описанию - кто на них, что на них, когда, где, с какого события; и уточнение только что показанных фото (другие годы, другой человек, только где они вместе). Аргументы не нужны: фраза целиком уйдёт в поиск фотоархива. Вопрос про одно фото (кто на нём, где снято, что написано, опиши), похожие на него, распечатать фото, кадры домашних камер - claude",
    "photo_indexing": "индексация фотоархива: args.action - start (запусти, начни), status (как идёт, сколько осталось), stop (останови)",
    "youtube_play": "включить на ютубе (YouTube) на телевизоре, только если сказано «ютуб» или на телевизоре открыт ютуб: args.feed - search (поиск ютуба), subscriptions (новое из моих подписок), liked (понравившиеся, лайки), playlist (мой плейлист, args.query - его название). Для search args.query - запрос, как его набрали бы в поиске ютуба: суть без слов команды (ева, найди, включи, покажи, на ютубе, видео, последний, новый, выпуск), ошибки распознавания исправлены, имена и каналы в именительном падеже, иностранные названия латиницей; args.order - date, только если сказано «последний», «новый», «свежий», «сегодняшний»; views - «самое популярное», «самое просматриваемое»; иначе order нет",
    "youtube_stop": "выключить / закрыть ютуб на телевизоре",
    "youtube_link": "привязать свой аккаунт ютуба к голосу (args.action start) или отвязать (args.action stop)",
    "print_screen": "распечатать то, что УЖЕ на экране, без описания что это: «распечатай это», «напечатай эту картинку / это фото / раскраску», «распечатай» без уточнения. Если сказано, что печатать, и это не «это» (список покупок, рецепт, фото с моря, отчёт) - claude",
}

SCHEMA = {
    "type": "object",
    "properties": {
        # first, so the model decides who is spoken to before what is asked
        "to_eva": {"type": "boolean"},
        "intent": {"type": "string", "enum": list(INTENTS)},
        # llama.cpp's grammar lets optional keys come only in this order: a key the
        # model skips past is gone. The examples write lib before query, so with
        # query first every library_find lost its title (2026-12-04, since 11-27 at least).
        # Keep the examples' key order the same as this one.
        "lib": {"type": "string", "enum": ["video", "music"]},
        "feed": {"type": "string", "enum": ["search", "subscriptions", "liked", "playlist"]},
        "query": {"type": "string"},
        "order": {"type": "string", "enum": ["date", "views"]},
        "time": {"type": "string"},
        "minutes": {"type": "integer"},
        "day": {"type": "string", "enum": ["today", "tomorrow", "week"]},
        "kind": {"type": "string", "enum": ["track", "selection", "album"]},
        "level": {"type": "integer"},
        "n": {"type": "integer"},
        "mode": {"type": "string", "enum": ["ascii", "image", "eq", "live2d"]},
        "panel": {"type": "string", "enum": ["chat", "stats"]},
        "action": {"type": "string", "enum": ["pause", "resume", "stop", "next", "previous", "start", "status", "home", "locate"]},
        "show": {"type": "boolean"},
        # said to the end? false: the person goes on («Ева, напиши моей маме» ...
        # pause ... «что я её жду») - the dialog waits for the rest
        "complete": {"type": "boolean"},
    },
    "required": ["to_eva", "intent"],
}

# Said with no name and out of a talk, the model put to_eva false before it looked at what was asked:
# «переключи аватар на символы» was "not for Eva" three times (2026-12-09 23:33) - even its own
# examples without a name came out false. Asked for the intent first (with no "ignore" to hide in) it
# names the command right and still says to_eva false for room talk (150 of 150 real phrases).
# Only her own look passes on that: nobody else in the house has an avatar or a chat panel.
# to_eva goes last there, optional (llama.cpp puts required keys first): right after the intent it ended
# the answer - «покажи живую модель» came without its mode. Left out it counts as false.
SCHEMA_NO_NAME = dict(SCHEMA, required=["intent"], properties={
    "intent": {"type": "string", "enum": [k for k in INTENTS if k != "ignore"]},
    **{k: v for k, v in SCHEMA["properties"].items() if k not in ("intent", "to_eva")},
    "to_eva": SCHEMA["properties"]["to_eva"]})
OWN_LOOK = {"avatar", "panel"}

SYSTEM = ("Ты классификатор фраз для домашнего голосового помощника Евы. Фраза распознана из речи "
          "и может содержать ошибки. Выбери ровно один intent и заполни нужные поля.\n\nIntents:\n"
          + "\n".join(f"- {k}: {v}" for k, v in INTENTS.items()) + """

Правила:
- Сначала to_eva: обращена ли фраза к Еве. Если обращения по имени нет и разговора с Евой нет - to_eva
  почти всегда false: в доме люди говорят друг с другом, с детьми, по телефону, работает телевизор.
  Исключение: явная команда помощнику (включи/выключи музыку, громче, тише, следующую песню) и смена её
  собственного вида на экране - аватар, её лицо, чат, панель статуса (avatar, panel): так говорят только ей.
- Если к Еве обратились по имени или идёт разговор с ней - to_eva true.
- to_eva false -> intent ignore.
- Если сомневаешься между простой командой и claude - claude.
- Вопрос, просьба рассказать, найти, посмотреть, передать, запомнить, показать данные - claude. Найти или показать
  фотографии из архива - photo_search, как бы ни было сказано.
- Камеры дома (что сняла камера, кто был на камере, кадр с камеры) - это не фотоархив: claude.
- "ева ты слушаешь", "ева ты тут" - claude.
- На телевизоре открыт ютуб: «найди / включи / покажи X», «последний выпуск X» - youtube_play, не claude и не library_find
  (если не сказано «в медиатеке»); «пауза», «дальше», «стоп» - video_control.
- «открой / включи ютуб», а что найти, не сказано - youtube_play без query: болтовня вокруг этих слов (люди говорят
  между собой) - не запрос. youtube_link stop - только при слове «отвяжи».
- music_* и what_playing - только про музыку; "стоп"/"выключи" при играющей музыке - music_stop.
- complete: false, если просьба явно не договорена и человек сейчас продолжит: не сказано,
  что написать или передать, что включить, или фраза оборвана на полуслове. Законченная
  просьба или вопрос - true.

Примеры (контекст: обращение по имени или разговор, если не сказано иначе):
"ева включи квин" -> {"to_eva":true,"intent":"music_play","query":"Queen","kind":"selection"}
"включи Bohemian Rhapsody" -> {"to_eva":true,"intent":"music_play","query":"Bohemian Rhapsody","kind":"track"}
"включи наутилус казанова" -> {"to_eva":true,"intent":"music_play","query":"Наутилус Помпилиус Казанова","kind":"track"}
"включи детские песни" -> {"to_eva":true,"intent":"music_play","query":"детские песни","kind":"selection"}
"хорошо включи ка мне наутилус" -> {"to_eva":true,"intent":"music_play","query":"Наутилус Помпилиус","kind":"selection"}
"ева включи" -> {"to_eva":true,"intent":"claude"}
"включи такую же как сейчас играла" -> {"to_eva":true,"intent":"claude"}
"сделай погромче" -> {"to_eva":true,"intent":"volume_up"}
"громкость на тридцать" -> {"to_eva":true,"intent":"volume_set","level":30}
"открой седьмое" -> {"to_eva":true,"intent":"screen_open","n":7}
"следующую страницу" -> {"to_eva":true,"intent":"screen_next"}
"ева открой видеотеку" -> {"to_eva":true,"intent":"library_open","lib":"video"}
"покажи мультики" -> {"to_eva":true,"intent":"library_open","lib":"video"}
"открой нашу музыку" -> {"to_eva":true,"intent":"library_open","lib":"music"}
"переключи на музыку" -> {"to_eva":true,"intent":"library_open","lib":"music"}
"покажи видео" -> {"to_eva":true,"intent":"library_open","lib":"video"}
"ева включи музыку" -> {"to_eva":true,"intent":"music_play"}
"найди в видеотеке историю игрушек" -> {"to_eva":true,"intent":"library_find","lib":"video","query":"история игрушек"}
"включи мультик тачки" -> {"to_eva":true,"intent":"library_find","lib":"video","query":"тачки"}
"открой первую" -> {"to_eva":true,"intent":"screen_open","n":1}
"включи третий" -> {"to_eva":true,"intent":"screen_open","n":3}
"поставь фильм на паузу" -> {"to_eva":true,"intent":"video_control","action":"pause"}
"следующую серию" -> {"to_eva":true,"intent":"video_control","action":"next"}
"хорошо можешь вернуться на главный экран" -> {"to_eva":true,"intent":"screen_close"}
"спасибо верни главный экран" -> {"to_eva":true,"intent":"screen_close"}
"покажи аниме лицо" -> {"to_eva":true,"intent":"avatar","mode":"image"}
"покажи живую модель" -> {"to_eva":true,"intent":"avatar","mode":"live2d"}
"поставь эквалайзер вместо лица" -> {"to_eva":true,"intent":"avatar","mode":"eq"}
"убери чат" -> {"to_eva":true,"intent":"panel","panel":"chat","show":false}
"покажи панель статуса" -> {"to_eva":true,"intent":"panel","panel":"stats","show":true}
"покажи расходы на продукты за октябрь" -> {"to_eva":true,"intent":"claude"}
"спасибо" -> {"to_eva":true,"intent":"ack"}
"хорошо я понял" -> {"to_eva":true,"intent":"ack"}
"ева покажи фото из устки" -> {"to_eva":true,"intent":"photo_search"}
"а есть у нас снимки где лиза с дедушкой на рыбалке" -> {"to_eva":true,"intent":"photo_search"}
"ева что мы делали прошлым летом покажи" -> {"to_eva":true,"intent":"photo_search"}
"найди фотки с сониного выпускного" -> {"to_eva":true,"intent":"photo_search"}
(на экране фото) "а теперь только те где мама тоже есть" -> {"to_eva":true,"intent":"photo_search"}
"опиши что на пятом фото" -> {"to_eva":true,"intent":"claude"}
"ева кто был в детской сегодня на камере" -> {"to_eva":true,"intent":"claude"}
"кто на третьем фото" -> {"to_eva":true,"intent":"claude"}
"ева ты слушаешь" -> {"to_eva":true,"intent":"claude"}
"ева напиши моей маме" -> {"to_eva":true,"intent":"claude","complete":false}
"ева передай папе что" -> {"to_eva":true,"intent":"claude","complete":false}
"ева напиши маме что я скоро буду" -> {"to_eva":true,"intent":"claude","complete":true}
"ева какая завтра погода" -> {"to_eva":true,"intent":"weather","day":"tomorrow"}
"ева дай прогноз погоды на неделю" -> {"to_eva":true,"intent":"weather","day":"week"}
"какая погода" -> {"to_eva":true,"intent":"weather","day":"today"}
"ева какая погода будет в кракове в субботу" -> {"to_eva":true,"intent":"claude","complete":true}
"ева выключи будильник" -> {"to_eva":true,"intent":"music_stop"}
"ева разбуди меня завтра в семь" -> {"to_eva":true,"intent":"alarm_set","time":"07:00","day":"tomorrow"}
"поставь будильник на три часа" -> {"to_eva":true,"intent":"alarm_set","time":"03:00"}
"ева буди меня по будням в семь" -> {"to_eva":true,"intent":"claude"}
"ева напомни в шесть позвонить бабушке" -> {"to_eva":true,"intent":"remind","query":"позвонить бабушке","time":"06:00"}
"напомни выключить суп через час" -> {"to_eva":true,"intent":"remind","query":"выключить суп","minutes":60}
"напомни через 5 минут проверить духовку" -> {"to_eva":true,"intent":"remind","query":"проверить духовку","minutes":5}
"ева напомни маше купить хлеб" -> {"to_eva":true,"intent":"claude"}
"засеки десять минут" -> {"to_eva":true,"intent":"timer","minutes":10}
"ева запусти индексацию" -> {"to_eva":true,"intent":"photo_indexing","action":"start"}
"ева что у меня завтра" -> {"to_eva":true,"intent":"calendar_day","day":"tomorrow"}
"что в календаре на неделю" -> {"to_eva":true,"intent":"calendar_day","day":"week"}
"какие у нас сегодня дела" -> {"to_eva":true,"intent":"calendar_day","day":"today"}
"ева сколько мы сейчас потребляем электричества" -> {"to_eva":true,"intent":"power"}
"сколько нагорело света за месяц" -> {"to_eva":true,"intent":"power"}
"сколько потратила тесла в октябре" -> {"to_eva":true,"intent":"claude"}
"ева распечатай это" -> {"to_eva":true,"intent":"print_screen"}
"распечатай пожалуйста эту раскраску" -> {"to_eva":true,"intent":"print_screen"}
"ева распечатай список покупок" -> {"to_eva":true,"intent":"claude"}
"ева напечатай фото с моря" -> {"to_eva":true,"intent":"claude"}
"распечатай фотографии бабушки" -> {"to_eva":true,"intent":"claude"}
"распечатай отчёт по электричеству" -> {"to_eva":true,"intent":"claude"}
"ева включи комп" -> {"to_eva":true,"intent":"device_wake","query":"комп"}
"включи компьютер пожалуйста" -> {"to_eva":true,"intent":"device_wake","query":"компьютер"}
"ева запусти пылесос" -> {"to_eva":true,"intent":"vacuum","action":"start"}
"ева пропылесось в зале" -> {"to_eva":true,"intent":"vacuum","query":"зал","action":"start"}
"ева убери на кухне пылесосом" -> {"to_eva":true,"intent":"vacuum","query":"кухня","action":"start"}
"ева пропылесось вокруг стола в зале" -> {"to_eva":true,"intent":"vacuum","query":"вокруг стола в зале","action":"start"}
"ева пусть максим уберёт детскую" -> {"to_eva":true,"intent":"vacuum","query":"детская","action":"start"}
"отправь максима убирать кухню через 5 минут" -> {"to_eva":true,"intent":"vacuum","query":"кухня","action":"start"}
"ева отправь максима домой" -> {"to_eva":true,"intent":"vacuum","action":"home"}
"ева отправь пылесос на базу" -> {"to_eva":true,"intent":"vacuum","action":"home"}
"поставь пылесос на паузу" -> {"to_eva":true,"intent":"vacuum","action":"pause"}
"ева где пылесос" -> {"to_eva":true,"intent":"vacuum","action":"locate"}
"ева сколько заряда у пылесоса" -> {"to_eva":true,"intent":"vacuum","action":"status"}
"ева включи на ютубе как собрать кубик рубика" -> {"to_eva":true,"intent":"youtube_play","feed":"search","query":"как собрать кубик рубика"}
"включи на ютюбе квин" -> {"to_eva":true,"intent":"youtube_play","feed":"search","query":"Queen"}
"ева включи новое из моих подписок на ютубе" -> {"to_eva":true,"intent":"youtube_play","feed":"subscriptions"}
"включи мои лайки на ютубе" -> {"to_eva":true,"intent":"youtube_play","feed":"liked"}
"ева включи на ютубе мой плейлист для тренировки" -> {"to_eva":true,"intent":"youtube_play","feed":"playlist","query":"для тренировки"}
"ева включи на ютубе последний выпуск вдудь" -> {"to_eva":true,"intent":"youtube_play","feed":"search","query":"вДудь","order":"date"}
(на телевизоре открыт ютуб) "ева найди последний выпуск редакции" -> {"to_eva":true,"intent":"youtube_play","feed":"search","query":"Редакция","order":"date"}
(на телевизоре открыт ютуб) "ева покажи самый популярный клип рамштайна" -> {"to_eva":true,"intent":"youtube_play","feed":"search","query":"Rammstein клип","order":"views"}
"ева поставь на ютубе что-нибудь про устройство чёрных дыр" -> {"to_eva":true,"intent":"youtube_play","feed":"search","query":"как устроены чёрные дыры"}
(на телевизоре открыт ютуб) "ева включи песню имэджин драгонс биливер" -> {"to_eva":true,"intent":"youtube_play","feed":"search","query":"Imagine Dragons Believer"}
(на телевизоре открыт ютуб) "ева найди лекцию дробышевского про неандертальцев" -> {"to_eva":true,"intent":"youtube_play","feed":"search","query":"Дробышевский неандертальцы лекция"}
(на телевизоре открыт ютуб) "ева покажи что нового у пьюдипая" -> {"to_eva":true,"intent":"youtube_play","feed":"search","query":"PewDiePie","order":"date"}
(на телевизоре открыт ютуб) "ева найди как приготовить плов" -> {"to_eva":true,"intent":"youtube_play","feed":"search","query":"как приготовить плов"}
(на телевизоре открыт ютуб) "ева покажи новое видео на канале галилео" -> {"to_eva":true,"intent":"youtube_play","feed":"search","query":"Галилео","order":"date"}
(на телевизоре открыт ютуб) "ева включи зарядку" -> {"to_eva":true,"intent":"youtube_play","feed":"search","query":"зарядка"}
"ева включи на ютубе мультик ну погоди" -> {"to_eva":true,"intent":"youtube_play","feed":"search","query":"Ну, погоди! мультфильм"}
"ева открой ютуб" -> {"to_eva":true,"intent":"youtube_play"}
"ну вот видишь как он тебя слушает ему надо сказать открой ютуб" -> {"to_eva":true,"intent":"youtube_play"}
"ева открой ютуб это не тот а другой он такой большой" -> {"to_eva":true,"intent":"youtube_play"}
"ева выключи ютуб" -> {"to_eva":true,"intent":"youtube_stop"}
"ева привяжи мой ютуб" -> {"to_eva":true,"intent":"youtube_link","action":"start"}
"отвяжи мой аккаунт ютуба" -> {"to_eva":true,"intent":"youtube_link","action":"stop"}
"ева станет там" -> {"to_eva":true,"intent":"unclear"}
Без имени и вне разговора:
"мам почему у меня такая книга" -> {"to_eva":false,"intent":"ignore"}
"ты должна немножко понимать" -> {"to_eva":false,"intent":"ignore"}
"а ты что будешь" -> {"to_eva":false,"intent":"ignore"}
"кто такая ольга" -> {"to_eva":false,"intent":"ignore"}
"переключи аватар на символы" -> {"to_eva":true,"intent":"avatar","mode":"ascii"}
"включи символьное лицо" -> {"to_eva":true,"intent":"avatar","mode":"ascii"}
"убери чат" -> {"to_eva":true,"intent":"panel","panel":"chat","show":false}
"выключи музыку" -> {"to_eva":true,"intent":"music_stop"}""")


def route(text, named=False, in_dialog=False, music_on=False, screen=None, last_reply=None, tv=None):
    """-> {"intent", ...args, "ms"} or None when the router is not reachable."""
    preempt()
    ctx = [f"Обращение по имени: {'да' if named else 'нет'}",
           f"Идёт разговор с Евой: {'да' if in_dialog else 'нет'}",
           f"Музыка играет: {'да' if music_on else 'нет'}",
           f"На экране: {screen or 'её лицо'}"]
    if tv:
        # the TV's YouTube app open: «найди X» is a search there (2026-12-05), not Claude's
        ctx.append(f"На телевизоре: {tv}")
    if last_reply:
        ctx.append(f"Последняя реплика Евы: {last_reply[:200]}")
    body = {"messages": [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": "\n".join(ctx) + f"\nФраза: «{text}»"}],
            "temperature": 0, "max_tokens": 80, "cache_prompt": True,
            "response_format": {"type": "json_object", "schema": SCHEMA if named or in_dialog else SCHEMA_NO_NAME}}
    t = time.time()
    try:
        req = urllib.request.Request(URL, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            out = json.loads(json.loads(r.read())["choices"][0]["message"]["content"])
    except Exception as e:
        log("router error:", e)
        return None
    if out.get("intent") not in INTENTS:
        return None
    if not out.get("to_eva") and not (named or in_dialog) and out["intent"] not in OWN_LOOK:
        out["intent"] = "ignore"
    out["ms"] = int(1000 * (time.time() - t))
    return out
