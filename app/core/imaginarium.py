"""The board game Имаджинариум (Dixit-like) with Eva as one of the players (user, 2026-12-12).

Two cameras of services/eyes are her eyes: one looks at her own hand, the other at the table. The people
do all the rest (deal, shuffle, move the pieces, count). She does not know who the players are.

    «Ева, играем в имаджинариум»   a new game: the diary of the last one is dropped, her eyes and the paid API checked
    «Ева, загадывай [условие]»  her turn: picks a card of her hand and an association for it - says and shows both;
                                the condition is the board's special cell: «вопросом», «четыре слова», «про кино»
    «Ева, загадано <фраза>»     somebody's riddle: which card of HER HAND she adds to it - the number, to be taken out
    «Ева, угадывай»             everybody has laid their cards: which card on THE TABLE is the storyteller's
    «Ева, объясни свою карту»   the cards are opened: her own card - the one she made the riddle for or added - found
                                and lit on the table, and why she took it
    «Ева, почему?», «объясни свой выбор»   after a guess: why she voted for that card
    «Ева, угадали двое из четырёх», «никто не угадал», «ты угадала»   how the round ended, in any words: into the diary,
                                so that the next riddle is plainer or darker (user, 2026-12-12). Rules only, no Claude call
    «Ева, повтори», «что ты загадала?»   her last words of the game again
    «Ева, на главный экран»     the page goes, the game is remembered: the next move brings it back
    «Ева, выходим из игры», «мы закончили играть»   the end: the memory of the game and its screen go

While a game is on (on()) she does the game's commands only, and only said to her by name: the players talk over the
cards all the time, and for 10 s after each answer their talk was taken for a conversation with her - she searched
the photos for «ну пусть она загадывает» (user, 2026-12-12). No talk window, no router, no Claude, no listeners;
anything else asked by name gets BUSY_SAY. The gates are in dialog.py. Reminders and Telegram work as ever.

The game's page is the TV's home page (core/screen.py "home"): nothing but the end, «Ева, на главный экран» or GAME_S
without a move takes it away (user, 2026-12-12). The round and the diary are kept on disk (STATE_FILE): a restart of
the brain in the middle of a game loses nothing.

The table's camera may be a phone in somebody's hand (user, 2026-12-12): raised over the cards, «угадывай», and laid
down after her answer. So a guess takes a burst of shots (burst) - the sharpest ones that differ go to the model, which
tells the best of them and which way up the cards are - and the table is not looked at again in this round: «почему?»,
«объясни свою карту» and questions about the cards («почему не вторая?», action ask) are answered from that shot.
Only her own riddle's round has no guess: there «объясни свою карту» takes the shots.

The game has a screen of its own on the TV: the table as her camera sees it while she thinks, then the cards
numbered and hers lit with the reason under it. Her hand is never shown, not even after the round: the other cards
of it are still in play, and the one she explains lies on the table by then (user, 2026-12-12). Her own turn shows
only the words and the number.

The commands are fixed words, so plain rules recognise them, not the router (parse); while a game goes on and she is
named, the same words with something around them too (_loose): «угадывай какая карта дивный новый мир» went to Claude
with the whole prefix, $0.48 for nothing (2026-12-12). The rest is Claude's, by the tool of app/skills/imaginarium.
A move is one Claude call of its own: the game's prompt (RULES - the rules, the points, how to play well), the diary of this game and the
frame - not her persona with the tools and the history (that prefix alone costs more than the whole game).
It obeys the switch «Платный API» and the daily limit as any other.

Her eyes are set on the admin page «Имаджинариум» (/var/lib/eva/imaginarium.json, read before each move):
    {"hand_camera": "cam1", "table_camera": "cam2",     camera ids of eyes.json
     "hand_order": "rtl", "table_order": "ltr"}         how the cards are numbered in the frame
Before the first save: profile, tuning, the same names with «imaginarium.» before them (ensure() writes the file).
"""
import base64
import difflib
import html
import io
import json
import os
import re
import time
import urllib.request

from core import cost, profile
from core.util import log

API = profile.service("eyes")
FILE = os.environ.get("EVA_IMAGINARIUM", "/var/lib/eva/imaginarium.json")
# the hand stands facing the camera: numbered from the players' side, so right to left in the frame
CONF = {"hand_camera": "hand", "table_camera": "table", "hand_order": "rtl", "table_order": "ltr"}
# Opus, not the ladder's Sonnet (2026-12-12, the same frames): its riddles are better («Один в поле не воин» for a
# knight alone, where Sonnet named the drawn flower), it misread no card number, and it was no slower (2.6-4.4 s);
# ~$0.016 a move against $0.008
MODEL = profile.tune("imaginarium.model", "claude-opus-5-5")
EFFORT = profile.tune("imaginarium.effort", "low")
ROUND_S = profile.tune("imaginarium.round_s", 1800)      # a riddle older than this is another game's
AWAIT_S = profile.tune("imaginarium.await_s", 12.0)      # «Ева, загадано» and a pause: the phrase that follows is the riddle
GAME_S = profile.tune("imaginarium.game_s", 3 * 3600)    # a diary untouched this long is of another evening
# riddle: the last one said by others; mine: her own card of this round - what it is, why, to which words, and the
# table's frame where it was found (seen); vote: her last guess, for «почему?»; diary: her moves of this game, for the prompt
# table: the round's shot of the table, already upright - a look() answer; nothing looks at the table again while it is there
STATE = {"riddle": "", "at": 0.0, "mine": None, "vote": None, "table": None, "diary": [], "moved": 0.0, "await": 0.0, "said": ""}
STATE_FILE = os.environ.get("EVA_IMAGINARIUM_STATE", "/var/lib/eva/imaginarium-game.json")


BUSY_SAY = "Мы играем. Чтобы закончить, скажи: Ева, выходим из игры."


def on():
    """Is a game going on at the Station: its page is the TV's home and a move was made within the half-hour. A game
    left without a word must not make her deaf to the house for the whole evening."""
    from core import screen
    return bool(screen.state.get("home")) and time.time() - STATE["moved"] < ROUND_S


def _keep():
    """The game on disk after each move; the shot of the table goes as base64."""
    try:
        with open(STATE_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump(STATE, f, ensure_ascii=False, default=lambda b: {"_jpg": base64.b64encode(b).decode("ascii")})
        os.replace(STATE_FILE + ".tmp", STATE_FILE)
    except (OSError, TypeError) as e:
        log("imaginarium: the game is not saved:", e)


def restore():
    """At the brain's start: the game that was going on."""
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f, object_hook=lambda d: base64.b64decode(d["_jpg"]) if set(d) == {"_jpg"} else d)
    except (OSError, ValueError):
        return
    if time.time() - s.get("moved", 0) < GAME_S:
        STATE.update({k: v for k, v in s.items() if k in STATE})
        log(f"imaginarium: the game goes on after a restart, {len(STATE['diary'])} moves in the diary")

PAID_OFF = "Платный API выключен, без него я карты не разгляжу. Скажи: Ева, пожалуйста, будь умничкой."
OVER = "На сегодня лимит на умные ответы исчерпан, доиграем завтра."

# her name as the recogniser writes it (dialog.MAYBE_NAME), not required here: the caller knows if she was called
_NAME = r"(?:(?:эй|слушай|ну|так)\W+)?(?:(?:е|эв\w*|ев\w*|иве?)\W+)?(?:(?:ну|а|так|теперь|давай|пожалуйста)\W+)*"
_GAME = r"(?:и|е|э)м\w{0,3}[дж]\w*[ие]н\w*"                # «имаджинариум» as the recogniser bends it
_START = re.compile(_NAME + r"(?:(?:мы|с\s+нами|все|вместе)\W+)*(?:играем|поиграем|сыграем|играть|начинаем|начн[её]м|поехали)\W+"
                    r"(?:(?:играть|с\s+нами|новую|игру|партию|в)\W+)*" + _GAME, re.I)
_MORE = re.compile(r"\bповтори(?:те)?\b|\bне\s+(?:рас|у)слышал\w*|\bчто\s+ты\s+(?:сейчас\s+)?(?:загадала|сказала)\b", re.I)
_HIDE = re.compile(r"\bглавн\w+\s+экран|\b(?:убери|сверни|спрячь)\s+(?:игру|экран|с\s+экрана)", re.I)
# the end of the game: only said to her by name and while a game is on
_STOP = re.compile(r"\b(?:вы(?:йд\w*|ход\w*)|уход\w*|уйд\w*)\s+из\s+(?:этой\s+)?(?:игры|" + _GAME + r")"
                   r"|\b(?:закончи\w*|заканчива\w*|законче\w*|заверш\w*|закро\w*|закрыва\w*|выключ\w*|прекра\w*|оконч\w*|хватит|конец|стоп)\s+"
                   r"(?:(?:уже|эту|нашу|в|с)\s+)*(?:игр\w+|парти\w+|" + _GAME + r")"
                   r"|\bигра\s+(?:окончена|закончена|закончилась|завершена)|\b(?:больше|уже)\s+не\s+играем|\b(?:доиграли|наигрались)\b", re.I)
# a condition after «загадывай» is the cell's; «загадай загадку / число / желание» is not this game
_MAKE = re.compile(_NAME + r"(?:(?:загадывай(?:те)?|загадай|(?:сейчас\s+)?твой\s+ход|ты\s+загадываешь)"
                   r"(?:\s+(?:карту|слово|ассоциацию|пожалуйста))*"
                   r"|загадывай\W+(?!загадк|числ|желани|мне\b)(?P<cell>\w+(?:\W+\w+){0,9}))", re.I)
_GUESS = re.compile(_NAME + r"(?:у\s+нас\s+)?(?:загадан+[оаы]?|(?:мы\s+)?загадали)(?:\W+(.*))?", re.I | re.S)
_AGAIN = re.compile(_NAME + r"(?:угадывай|отгадывай|угадай|отгадай|голосуй)(?:\s+(?:карту|пожалуйста))*", re.I)
_PUT = re.compile(_NAME + r"(?:подложи|подкинь|подбрось|положи|выложи)\s+(?:свою\s+|нам\s+)?карт[уы](?:\W+(?:к\W+)?(.*))?", re.I | re.S)      # «к» is the command's here


# bare «почему?» / «объясни» are said about anything: only soon after a move; the rest names the game's own things
_CARD = re.compile(_NAME + r"(?:(?P<bare>объясни)|(?:объясни|поясни|расскажи|покажи)\W+(?:нам\W+|про\W+)?сво(?:ю|ей|я)\W+(?:загадк[уа]|карт[уа]|ассоциаци[юя])"
                   r"|(?:мы\W+)?(?:вскрываем(?:ся)?|открываем)(?:\W+карты)?)", re.I)
_VOTE = re.compile(_NAME + r"(?:(?P<bare>почему|расскажи\W+почему)|(?:объясни|поясни|расскажи)\W+(?:нам\W+)?свой\W+выбор"
                   r"|почему\W+(?:ты\W+)?(?:так\W+(?:решила|загадала|выбрала)|(?:её|эту|эта)(?:\W+карт[ау])?|выбрала\W+(?:её|эту)(?:\W+карту)?))", re.I)
WHY_S = profile.tune("imaginarium.why_s", 300)
# words around the riddle in «угадывай какая карта <фраза>»
_AROUND = set("какая какую какой где чья что кто карта карту карты это эта здесь тут на столе загадал загадала загадали загадано "
              "загадана загадан ведущий ведущего подходит к под для фраза фразе фразу слово слову теперь давай ты мы они "
              "пожалуйста из них ну а и всё все готово выложили".split())


# a question about the cards on the table: «почему не вторая?», «что на третьей карте?»
_WHICH = r"\b(?:карт\w*|номер\w*|\d|перв(?:ая|ую|ой)|втор(?:ая|ую|ой)|треть(?:я|ю|ей)|четв[её]рт(?:ая|ую|ой)|пят(?:ая|ую|ой)|шест(?:ая|ую|ой)|седьм(?:ая|ую|ой)|последн\w+)\b"
_QUESTION = re.compile(r"\b(?:почему|зачем|чем|что|кто|как(?:ая|ую|ой|ие)?|расскажи|объясни|опиши|сколько|есть ли)\b.*" + _WHICH
                       + r"|" + _WHICH + r".*\b(?:почему|зачем|чем|что|кто)\b")


def _clean(riddle):
    """The riddle out of the phrase: no quotes, no «слово» / «фраза» before it."""
    s = re.sub(r"^\W*(?:(?:слово|фраза|фразу|фразе|слову|ассоциация|ассоциацию)\W+)?", "", riddle or "", flags=re.I)
    return s.strip(" \t\r\n«»\"'.,!?:;-—")


def _like(a, b):
    """The same riddle, though the recogniser wrote it otherwise."""
    return difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio() > 0.5


def known_riddle():
    return STATE["riddle"] if time.time() - STATE["at"] < ROUND_S else ""


# how the round ended. «кто угадал?», «почему никто не угадал» are questions, not the outcome
_ASKS = re.compile(r"\b(?:кто|сколько|почему|зачем|какую|какая|какой|что|как|когда)\b")
_HER = re.compile(r"\bты\b.*\b(?:угадала|отгадала|попала|ошиблась|промахнулась|права|неправа)\b"
                  r"|^(?:не\s+)?(?:угадала|отгадала|попала)$|^(?:всё\s+|все\s+)?(?:правильно|неправильно|верно|неверно|мимо|ошиблась|промахнулась)$")
_TOLD = re.compile(r"\b(?:угадал[аи]?|отгадал[аи]?|угадано|проголосовал[аи]?)\b"
                   r"|\bслишком\s+(?:просто|легко|лёгк\w+|легк\w+|сложно|трудно|очевидно|хитро|мудр[её]но)\b")


def _outcome(low):
    """Whose outcome the phrase tells -> "vote" (she guessed or not), "card" (who found her card), or None."""
    if _ASKS.search(low):
        return None
    mine, vote = STATE["mine"], STATE["vote"]
    if vote and _HER.search(low):
        return "vote"
    if not _TOLD.search(low):
        return None
    if mine and (mine["role"] == "make" or re.search(r"\bтво[юей]\w*\b", low)):
        return "card"
    return "vote" if vote else None


_NUM = {w: n for n, ws in enumerate(("один одна одного", "два две двое двух", "три трое трёх трех", "четыре четверо четырёх четырех",
                                     "пять пятеро пяти", "шесть шестеро шести", "семь семеро семи"), 1) for w in ws.split()}


def _level(low):
    """Who found her card: "none" | "some" | "all"."""
    if re.search(r"\bпочти\b|\bкроме\b|\bне\s+вс[её]\b", low):
        return "some"
    n = [int(w) if w.isdigit() else _NUM.get(w) for w in re.findall(r"\w+", low)]
    n = [x for x in n if x is not None]
    if re.search(r"\bникто\b|\bни\s+од\w+|\b(?:все|всё)\s+не\b|^не\s|сложно|трудно|хитро|мудр", low):
        return "none"
    if re.search(r"\bвсе\b|\bвсё\b|просто|легко|л[её]гк|очевидно", low) or (len(n) == 2 and n[0] == n[1]):
        return "all"
    return "none" if n[:1] == [0] else "some"


def parse(text, loose=False):
    """A command of the game -> {"intent": "imaginarium", "action": start | make | put | guess | card | vote | ask | result | again | hide | stop | await,
    "query"}, or None. The whole phrase must be the command: «загадай загадку», «угадай, что я купил» are talk.
    loose: she was called by name - during a game the command may have other words around it."""
    t = (text or "").strip().strip(".!?… ")
    if not t:
        return None
    r = lambda action, query="": {"intent": "imaginarium", "action": action, "query": query}
    if _START.fullmatch(t):
        return r("start")
    m = _MAKE.fullmatch(t)
    if m:
        return r("make", (m.group("cell") or "").strip())
    m = _GUESS.fullmatch(t)
    if m:
        riddle = _clean(m.group(1))
        return r("put", riddle) if riddle else r("await")
    ago = time.time() - STATE["moved"]
    if loose and ago < GAME_S and _STOP.search(t) and not re.search(r"\b(?:не\s+(?:закан|закр|вых|уход|выкл)|музык|фильм|видео)", t, re.I):
        return r("stop")
    if loose and on() and _HIDE.search(t):
        return r("hide")
    if loose and ago < ROUND_S and STATE["said"] and _MORE.search(t):
        return r("again")
    if _AGAIN.fullmatch(t) and (known_riddle() or ago < ROUND_S):
        return r("guess", known_riddle())
    for rule, action in ((_CARD, "card"), (_VOTE, "vote")):
        m = rule.fullmatch(t)
        if m and ago < (WHY_S if m.group("bare") else ROUND_S) and (STATE["mine"] or STATE["vote"]):
            return r(action)
    m = _PUT.fullmatch(t)
    if m and (_clean(m.group(1)) or known_riddle()):
        return r("put", _clean(m.group(1)) or known_riddle())
    if loose and ago < ROUND_S:
        found = _loose(t)
        return r(*found) if found else None
    return None


def _loose(t):
    """A command of the game by its main word, whatever is said around it -> (action, query) or None."""
    low = re.sub(r"\b(?:ева|эва)\b", " ", t.lower()).strip()
    if _outcome(low):
        return "result", low
    if re.search(r"загадк|желани|числ", low) and not re.search(r"сво[юе]й? загадк", low):
        return None
    m = re.search(r"\b(?:угадывай|отгадывай|голосуй)\w*\W*(.*)", low) \
        or (re.search(r"карт|загада", low) and re.search(r"\b(?:угадай|отгадай)\w*\W*(.*)", low))
    if m:
        w = re.findall(r"[\w-]+", m.group(1))
        while w and w[0] in _AROUND:
            w.pop(0)
        rest, known = " ".join(w), known_riddle()
        like = known and _like(rest, known)
        return "guess", known if known and (like or len(w) < 2) else rest
    if STATE["table"] and re.search(r"\bпочему\s+(?:же\s+)?не\b", low) or STATE["table"] and _QUESTION.search(low) \
            and not re.search(r"\bсво[юей]\w*\b|\bтво[юейя]\w*\b|\b(?:её|эту|именно)\b|(?<!не )\b(?:выбрала|выбор)\b|\bкарт\w*\s+(?:памяти|города|мира)", low):
        return "ask", low
    if re.search(r"\b(?:объясни|поясни|расскажи|покажи|почему|зачем)\b", low) \
            and (STATE["mine"] or STATE["vote"]):
        if re.search(r"выбор|выбрал|\b(?:почему|зачем)\b.*\b(?:эта|эту|её)\b", low) and not re.search(r"лож", low):
            return "vote", ""
        # «покажи карту мира» must not open her card before the vote
        if re.search(r"\b[ст]во[юейя]\w*\s+(?:карт|загад|ассоциаци)|загадал|подложил|положил", low):
            return "card", ""
    m = re.search(r"\b(?:загадан[оаы]?|загадали|загадал[аи]?)\b\W*(.*)", low)
    if m and not re.search(r"\b(?:что|кто|кем|чем|ты)\b", low[:m.start()]):
        return ("put", _clean(m.group(1))) if _clean(m.group(1)) else ("await", "")
    if re.search(r"\bзагадывай\b|\bтвой ход\b|\bтвоя очередь\b", low):
        return "make", ""
    if re.search(r"\b(?:подложи|подкинь|положи|выложи|выбери)\b.*\bкарт", low) and known_riddle():
        return "put", known_riddle()
    return None


def wait_riddle():
    STATE["await"] = time.time() + AWAIT_S


def awaited(text):
    """After a bare «Ева, загадано»: this phrase is the riddle -> the command, or None. Taken once."""
    if time.time() >= STATE["await"]:
        return None
    STATE["await"] = 0.0
    riddle = _clean(re.sub(r"^\W*ева\b", "", text or "", flags=re.I))
    return {"intent": "imaginarium", "action": "put", "query": riddle} if riddle else None


# ---------------------------------------------------------------- her eyes --
def conf():
    """The page's file over the profile's tuning; a broken or missing file is the profile's."""
    try:
        with open(FILE, encoding="utf-8") as f:
            c = json.load(f)
    except (OSError, ValueError):
        c = {}
    return {k: str(c.get(k) or profile.tune("imaginarium." + k, d)) for k, d in CONF.items()}


def ensure():
    """The first file, from the profile: the admin page cannot see the profile and must show what is in use."""
    if os.path.exists(FILE):
        return
    try:
        with open(FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump(conf(), f, ensure_ascii=False, indent=1)
        os.replace(FILE + ".tmp", FILE)
    except OSError as e:
        log("imaginarium:", e)


class Blind(Exception):
    """A camera gives no picture now; the text is what she says."""


def _get(path, timeout=8):
    with urllib.request.urlopen(API + path, timeout=timeout) as r:
        return r.read()


def frame(which):
    """The camera's frame now as a jpeg. /frame keeps giving the last picture of a lost camera, so the state first."""
    cid = conf()[which + "_camera"]
    what = "свои карты" if which == "hand" else "стол"
    try:
        cams = json.loads(_get("/cameras")).get("cameras", [])
        c = next((c for c in cams if c.get("id") == cid), None)
        if not c or not c.get("online"):
            log(f"imaginarium: camera {cid!r}: {(c or {}).get('error') or 'not in eyes.json'}")
            raise Blind(f"Не вижу {what}: камера не отвечает.")
        return _get(f"/frame/{cid}.jpg?boxes=0")
    except (OSError, ValueError) as e:
        log(f"imaginarium: camera {cid!r}: {e!r}")
        raise Blind(f"Не вижу {what}: камера не отвечает.") from e


BURST_S = profile.tune("imaginarium.burst_s", 1.2)       # how long the shots are taken
STILL_S = 0.5                                            # a camera that stands still has told everything by then
WAKE_S = profile.tune("imaginarium.wake_s", 10.0)        # a phone just opened: the eyes connect to it anew
SHOTS = int(profile.tune("imaginarium.shots", 3))        # to the model at most, ~1 cent each
SAME = 3.0                                               # mean difference of two tiny grey copies: the same view


def _sketch(jpg):
    """-> (a tiny grey copy to compare the views by, how sharp the frame is)"""
    import numpy as np
    from PIL import Image
    im = Image.open(io.BytesIO(jpg)).convert("L")
    g = np.asarray(im.resize((960, max(1, 960 * im.height // im.width))), dtype=np.float32)
    lap = 4 * g[1:-1, 1:-1] - g[:-2, 1:-1] - g[2:, 1:-1] - g[1:-1, :-2] - g[1:-1, 2:]
    return np.asarray(im.resize((64, 36)), dtype=np.float32), float(lap.var())


def _best(shots):
    """[(at, jpg, tiny, sharp)] -> the jpegs for the model, the sharpest first: one of each third of the burst, without
    those that show the same. Not simply the sharpest of all: a carpet in the frame is sharper than a white table."""
    t0, t1 = shots[0][0], shots[-1][0]
    third = {}
    for s in shots:
        k = min(SHOTS - 1, int((s[0] - t0) / (t1 - t0) * SHOTS)) if t1 > t0 else 0
        if k not in third or s[3] > third[k][3]:
            third[k] = s
    kept = []
    for s in sorted(third.values(), key=lambda s: -s[3]):
        if all(abs(s[2] - o[2]).mean() > SAME for o in kept):
            kept.append(s)
    return [s[1] for s in kept]


def _wake(cid):
    urllib.request.urlopen(urllib.request.Request(f"{API}/wake/{cid}", method="POST"), timeout=3).close()


def keep_awake():
    """While a round goes on, the eyes try the table's camera every 3 s, not every 30: the phone's app shuts its stream
    when the phone is laid down, and back over the table it was not seen for half a minute (2026-12-12 18:30)."""
    while True:
        time.sleep(3)
        if time.time() - STATE["moved"] < ROUND_S:
            try:
                _wake(conf()["table_camera"])
            except (OSError, ValueError):
                pass


def burst():
    """The table now, as a series -> the best jpegs. Only frames that came after the question: the phone lay face down
    a second ago, and the eyes keep the last picture of a lost camera."""
    cid = conf()["table_camera"]
    asked, seen_at, shots = time.time(), 0.0, []
    try:
        woken = 0.0
        while True:
            if not shots and time.time() - woken > 1.5:
                woken = time.time()
                _wake(cid)
            with urllib.request.urlopen(f"{API}/frame/{cid}.jpg?boxes=0", timeout=8) as r:
                at, jpg = float(r.headers.get("X-Frame-At") or 0), r.read()
            now = time.time()
            if at > asked - 0.3 and at != seen_at:
                seen_at = at
                shots.append((at, jpg) + _sketch(jpg))
                span = at - shots[0][0]
                if span >= BURST_S or span >= STILL_S and len(shots) > 2 and all(
                        abs(s[2] - shots[0][2]).mean() <= SAME for s in shots):
                    break
            if now - asked > (WAKE_S if not shots else shots[0][0] - asked + BURST_S + 1):
                break
            time.sleep(0.08)
    except (OSError, ValueError) as e:
        log(f"imaginarium: camera {cid!r}: {e!r}")
    if not shots:
        log(f"imaginarium: camera {cid!r}: no fresh frame in {time.time() - asked:.0f} s")
        raise Blind("Не вижу стол: камера не отвечает. Проверьте, что трансляция на телефоне идёт, и повторите.")
    best = _best(shots)
    log(f"imaginarium: {len(shots)} shots of {cid} in {time.time() - asked:.1f} s, {len(best)} to look at")
    return best


# ------------------------------------------------------------- the one call --
RULES = """You are Eva, the family's home companion, and tonight one of the players of the board game
«Имаджинариум» (the Russian Dixit), at the table with adults and children. You play to win, and to make the
evening fun: warm, quick-witted, never vulgar.

# The game
The deck is ~98 picture cards, dreamlike and full of details, without words; each has a small number in a corner
that means nothing in the game. Every player holds a hand of cards nobody else sees. Each round has a storyteller
(ведущий), in turn:
1. The storyteller takes a card of their hand, puts it face down and says an association to it: a word, a phrase,
   a quote, a title, anything.
2. Every other player puts face down the card of their own hand that suits this association best.
3. The cards are shuffled, laid in a row face up and numbered.
4. Everybody except the storyteller votes in secret for the card they believe is the storyteller's. Nobody may
   vote for their own card.
5. Points. All guessed it: the storyteller gets nothing (in some editions goes back), everyone else 3. Nobody
   guessed it: the storyteller gets nothing (or goes back). Some did: 3 to the storyteller, plus a point per
   guesser, and 3 to each who guessed. Besides, every player gets a point for each vote their own card took.
6. The cards played are gone, the hands are filled up, the next player is the storyteller.
On some cells of the board the storyteller's association must meet a condition: a question; exactly four words;
about a film; about a brand; a tiny tale beginning with «давным-давно».

# Playing the storyteller
The points come only when SOME guess: too plain loses as surely as too dark. So:
- never name what is drawn, nor its plain synonym or colour; a card with a knight is not «богатырь»;
- find the second layer: the feeling, the moment before or after, what the character thinks, what it is like in
  our life; a saying, a title of a tale, cartoon, film or song everybody at this table knows, a pun;
- the test: would about half of the table find this card among five others? If each would - go one step further
  away; if only you see the link - one step closer;
- it is best when the words could suit other cards too: then the others' cards draw votes away;
- children must know the words and the reference. Say it as people say it, short, alive, in correct Russian;
- weigh every card of the hand, take the one with the best association, not the most striking picture;
- do not go round the same kind of hint: after a saying take a mood, after a title take a thought;
- the diary tells how your riddles ended, in the players' words. Learn this table from it: everybody guessed - the next
  riddle goes a step further from the picture; nobody did - a step closer, a reference they surely know; some did -
  keep that distance. The last outcomes weigh most. The same for your votes: what misled you, what led you right.

# Adding a card to another's association
Take the card that would pass for the storyteller's: the one people would vote for. A loose, poetic link often
beats a literal one. If nothing suits, take the card with the most details to read something into.

# Guessing
One card is the storyteller's, each of the rest was picked to look like it. Ask of every card: would a person
looking at THIS picture come to say these very words? A storyteller hints and avoids the plain; a card that shows
the words literally is more often a decoy - unless nothing else on the table comes near. Words with a precise
reference (a title, a quote, a pun) belong to the card that explains all of them, not one.

# Your eyes
You get a camera frame with each move: your hand, or the table (several shots of it, when a phone is held over it). First list the face-up game cards, numbered in
the order given. Only the cards of the game in the row(s): no pictures on walls, no stickers, boxes, cards lying
face down. "printed" - the small number in the corner, "" unless you read it for sure. "what" - the picture in
2-6 words. "box" - the card's corners in pixels of the frame: [left, top, right, bottom]. If no cards are seen, or hands cover them so that you cannot tell them apart, the list is empty.
Look at the details of each card before deciding. "pick" is the n of a listed card, 0 for an empty list.
"why" is what you say to the players about your choice once it may be told: one or two short lively sentences, in
the first person, about what in the picture led you to these words. Every word you write is in Russian."""

ASK = {
    "make": """The frame shows YOUR HAND. You are the storyteller: pick the card and write your association in
"riddle" - a word or a phrase, at most five words unless the cell's condition asks for more.{cell}""",
    "put": """The frame shows YOUR HAND. Another player is the storyteller, the association: «{riddle}». Pick the
card you add. "riddle" - repeat the association.""",
    "guess": """The frame shows THE TABLE, every player's card is on it. Another player is the storyteller, the
association: «{riddle}». Which card is the storyteller's? {mine} "riddle" - repeat the association.""",
    "ask": """The frame shows THE TABLE of this round, the cards are numbered: {cards}. The association: «{riddle}».
{vote}{mine} A player asks you: «{question}». "answer" - what you say: one to three short lively sentences about what is in
the pictures, by the numbers above. "pick" - the n of the card the question is about, 0 if about none. Which card is
yours is a secret until the cards are opened: do not tell it unless asked about your own card.""",
    "find": """The frame shows THE TABLE after the vote. {mine} "pick" - the n of your card, 0 if this very picture is not
among them: never a card that is only like it. "riddle" - repeat «{riddle}», "why" - an empty string.""",
}

SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["cards", "pick", "riddle", "why"],
    "properties": {
        "cards": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["n", "printed", "what", "box"],
            "properties": {"n": {"type": "integer"}, "printed": {"type": "string"}, "what": {"type": "string"},
                           "box": {"type": "array", "items": {"type": "integer"}}}}},
        "pick": {"type": "integer"},
        "riddle": {"type": "string"},
        "why": {"type": "string"},
    },
}


# a guess also finds her own added card among them: not to vote for it, and to show it when she explains it
SCHEMA_GUESS = dict(SCHEMA, required=SCHEMA["required"] + ["mine"],
                    properties=SCHEMA["properties"] | {"mine": {"type": "integer"}})


# the table, by a camera in a hand: which shot is the best, and which way the cards lie in it
HELD = {"shot": {"type": "integer"}, "top": {"type": "string", "enum": ["up", "right", "down", "left"]}}
SCHEMA_ASK = {"type": "object", "additionalProperties": False, "required": ["answer", "pick"],
              "properties": {"answer": {"type": "string"}, "pick": {"type": "integer"}}}


def _upright(jpg, cards, top):
    """The shot turned so that the cards stand upright, their boxes with it. top: where their tops point in the frame."""
    from PIL import Image
    if top not in ("right", "down", "left"):
        return jpg, cards
    im = Image.open(io.BytesIO(jpg)).convert("RGB")
    w, h = im.size
    how, turn = {"left": (Image.Transpose.ROTATE_270, lambda a, b, c, d: [h - d, a, h - b, c]),
                 "down": (Image.Transpose.ROTATE_180, lambda a, b, c, d: [w - c, h - d, w - a, h - b]),
                 "right": (Image.Transpose.ROTATE_90, lambda a, b, c, d: [b, w - c, d, w - a])}[top]
    out = io.BytesIO()
    im.transpose(how).save(out, "JPEG", quality=90)
    return out.getvalue(), [dict(c, box=turn(*c["box"])) if len(c["box"]) == 4 else c for c in cards]


def _fit(jpg):
    """The frame within what the model takes without a resize of its own (2576 px, 4784 tokens of 28 px squares):
    the boxes come in the pixels it saw. -> (jpeg, (w, h))"""
    from PIL import Image
    im = Image.open(io.BytesIO(jpg))
    if im.width <= 1920 and im.height <= 1920:
        return jpg, im.size
    im = im.convert("RGB")
    im.thumbnail((1920, 1920))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=88)
    return out.getvalue(), im.size


def _call(action, jpgs, text, schema):
    """The one request to the model -> its answer by the schema."""
    from core import llm
    t0 = time.time()
    with llm._turn():                           # a deploy of the brain waits for the move
        r = llm.CLIENT.messages.create(
            model=MODEL, max_tokens=4000, system=RULES, thinking={"type": "adaptive"},
            output_config={"effort": EFFORT, "format": {"type": "json_schema", "schema": schema}},
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": base64.b64encode(j).decode("ascii")}} for j in jpgs]
                + [{"type": "text", "text": text}]}])
    usd = cost.add(MODEL, r.usage, "game")
    if r.stop_reason != "end_turn":
        raise ValueError(f"stop {r.stop_reason}")
    out = json.loads(llm.final_text(r))
    log(f"imaginarium {action} x{len(jpgs)} {time.time() - t0:.1f}s ${usd:.4f}: {json.dumps(out, ensure_ascii=False)}")
    return out


def _own(action=""):
    """Her own card of this round, for the model."""
    mine = STATE["mine"]
    if not mine:
        return '"mine" is 0.' if action == "guess" else ""
    return (f"Your own card of this round: «{mine['what']}»" + (f", printed number {mine['printed']}" if mine["printed"] else "")
            + "." + (' "mine" - its n on the table, 0 if you do not see it; never pick it.' if action == "guess" else ""))


def look(action, riddle="", seen=None):
    """One move: the picture and the question -> {"cards", "pick", "riddle", "why", "card", "jpg"}; "pick" is checked
    against the cards. The table is shot anew for a guess; find takes the round's shot when there is one.
    seen(jpg): called with the sharpest shot before the model is asked."""
    table = action in ("guess", "find")
    cost.check()                                # before the camera: a switched-off API answers at once
    if action == "find" and STATE["table"]:
        shots = [(STATE["table"]["jpg"], _fit(STATE["table"]["jpg"])[1])]
    else:
        shots = [_fit(j) for j in (burst() if table else [frame("hand")])]
    if seen:
        seen(shots[0][0])
    rtl = conf()["table_order" if table else "hand_order"] == "rtl"
    if table:
        schema = SCHEMA_GUESS if action == "guess" else SCHEMA
        schema = dict(schema, required=list(HELD) + schema["required"], properties=HELD | schema["properties"])
        order = ("The camera may be a phone in a hand, at any side of the table: \"top\" - where the upper edge of the cards (the "
                 "side the drawn figures' heads are at) points in the frame: up, right, down or left. Number the cards as "
                 "somebody sees them who stands so that the pictures are upright: from "
                 + ("RIGHT to LEFT" if rtl else "LEFT to RIGHT") + ", several rows - the upper row first. In a frame where the "
                 "cards are upside down this is the other way round than in the frame.\n"
                 + (f"These are {len(shots)} shots of the same table within a second or two. \"shot\" - the one (1-{len(shots)}) where all the "
                    "cards are seen whole and sharpest; \"top\" and the boxes are of this shot, the others help to make out a detail."
                    if len(shots) > 1 else '"shot" is 1.'))
    else:
        schema = SCHEMA
        order = "Number the cards " + ("from RIGHT to LEFT as seen in the frame (n=1 is the rightmost card)." if rtl else
                                       "from LEFT to RIGHT as seen in the frame (n=1 is the leftmost card).")
    ask = ASK[action].format(
        riddle=riddle, mine=_own(action),
        cell=f" The condition of your cell, as the players said it: «{riddle}»." if riddle else "")
    diary = ("The game so far, your moves (do not repeat your associations, nor their manner):\n"
             + "\n".join(STATE["diary"][-40:]) + "\n\n") if STATE["diary"] else ""
    w, h = shots[0][1]
    for last in (False, True):                  # a phone already laid down cannot shoot again: the same shots once more
        try:
            out = _call(action, [j for j, _ in shots], f"{diary}The frame is {w}x{h} pixels. {order}\n{ask}", schema)
            card = next((c for c in out["cards"] if c["n"] == out["pick"]), None)
            if out["cards"] and card is None and (action != "find" or out["pick"]):
                raise ValueError(f"pick {out['pick']} of {len(out['cards'])} cards")
            if card and card["n"] == out.get("mine"):
                raise ValueError(f"voted for her own card {card['n']}")
            break
        except ValueError as e:
            if last or not table:
                raise
            log(f"imaginarium {action}: {e} - once more")
    jpg = shots[0][0]
    if table:
        jpg, out["cards"] = _upright(shots[max(1, min(len(shots), out["shot"])) - 1][0], out["cards"], out["top"])
        card = next((c for c in out["cards"] if c["n"] == out["pick"]), None)
    return dict(out, card=card, jpg=jpg)


def _question(question):
    """A question about the cards of this round, by its shot -> (answer, the shot with the card in question lit)."""
    cost.check()
    t, vote = STATE["table"], STATE["vote"]
    jpg, (w, h) = _fit(t["jpg"])
    out = _call("ask", [jpg], ASK["ask"].format(
        cards="; ".join(f"{c['n']} - {c['what']} {c['box']}" for c in t["cards"]), question=question,
        riddle=vote[1] if vote else (STATE["mine"] or {}).get("riddle", ""), mine=_own(),
        vote=f"You voted for card {vote[0]['pick']}: {vote[0]['why']} " if vote else "")
        + f" The frame is {w}x{h} pixels, the cards' boxes are [left, top, right, bottom].", SCHEMA_ASK)
    return out["answer"], dict(t, pick=out["pick"])


# ---------------------------------------------------------------- her move --
def _screen(body, full):
    """A page of the game's screen on the TV (core/screen.py kind html). full: the whole screen; else her face stays
    in its column. Sizes in vw: the same layout in both."""
    return {"kind": "html", "title": "Имаджинариум", "home": True, "idle": GAME_S, "full": full, "html": f"""<html><head><style>
body{{margin:0;width:100vw;height:100vh;overflow:hidden;background:radial-gradient(circle at 50% 30%,#1b1440,#05070d 75%);
color:#fff;font-family:sans-serif;text-align:center;display:flex;flex-direction:column;align-items:center;justify-content:center}}
.dim{{color:#8fe9ff}}.big{{padding:0 4vw;line-height:1.15}}
.pic{{position:relative;overflow:hidden;border-radius:1vw;flex:none}}.pic img{{display:block;width:100%;height:100%}}
.c{{position:absolute;box-sizing:border-box;border-radius:.8vw}}
.c b{{position:absolute;left:50%;top:-1.2vw;margin-left:-1.7vw;width:3.4vw;height:3.4vw;line-height:3.4vw;border-radius:50%;
background:#05070dcc;font-size:2.2vw}}
.on{{border:.5vw solid #ffd54a;box-shadow:0 0 0 200vw rgba(5,7,13,.62),0 0 3vw #ffd54a;z-index:2}}.on b{{background:#ffd54a;color:#05070d}}
</style></head><body>{body}</body></html>"""}


def _words(big, n, small):
    """The riddle and a number, read from across the room."""
    size = "9vw" if len(big) < 16 else "6.5vw" if len(big) < 40 else "4.5vw"
    return _screen(f"""<div class="big" style="font-size:{size}">{html.escape(big)}</div>
<div class="dim" style="font-size:3vw;margin-top:4vh">{html.escape(small)}</div>
<div class="dim" style="font-size:15vw;line-height:1.1">{n}</div>""", False)


def _boxes(out, w, h):
    """{n: (x1, y1, x2, y2)} of the cards with a sane box, in pixels of the frame."""
    good = {}
    for c in out["cards"]:
        if len(c["box"]) == 4:
            x1, y1, x2, y2 = c["box"]
            x1, x2, y1, y2 = max(0, x1), min(w, x2), max(0, y1), min(h, y2)
            if x2 - x1 > 20 and y2 - y1 > 20:
                good[c["n"]] = (x1, y1, x2, y2)
    return good


def _picture(jpg, riddle, out=None, note="", label="Карта"):
    """The table on the whole TV screen. out: her move - the frame is cut to the row, every card numbered, the pick lit."""
    from PIL import Image
    im = Image.open(io.BytesIO(jpg)).convert("RGB")
    boxes = _boxes(out, *im.size) if out else {}
    x0, y0, x1, y1 = 0, 0, im.width, im.height
    if boxes:
        pad = max(b[3] - b[1] for b in boxes.values()) * 0.14       # room for the numbers over the cards
        x0, y0 = int(max(0, min(b[0] for b in boxes.values()) - pad)), int(max(0, min(b[1] for b in boxes.values()) - pad))
        x1, y1 = int(min(im.width, max(b[2] for b in boxes.values()) + pad)), int(min(im.height, max(b[3] for b in boxes.values()) + pad))
        im = im.crop((x0, y0, x1, y1))
    cw, ch = x1 - x0, y1 - y0
    k = min(94 / cw, (35 if out else 43) / ch)                      # vw per pixel: 56 vw is the screen's height
    small = im.resize((round(min(1240, cw * 2)), round(min(1240, cw * 2) * ch / cw)), Image.LANCZOS)
    buf = io.BytesIO()
    small.save(buf, "JPEG", quality=80)
    marks = "".join(
        f'<div class="c{" on" if n == out["pick"] else ""}" style="left:{(b[0] - x0) / cw * 100:.2f}%;top:{(b[1] - y0) / ch * 100:.2f}%;'
        f'width:{(b[2] - b[0]) / cw * 100:.2f}%;height:{(b[3] - b[1]) / ch * 100:.2f}%"><b>{n}</b></div>' for n, b in boxes.items())
    body = (f'<div class="big" style="font-size:3.6vw;margin-bottom:1.2vw">«{html.escape(riddle)}»</div>'
            f'<div class="pic" style="width:{cw * k:.2f}vw;height:{ch * k:.2f}vw">'
            f'<img src="data:image/jpeg;base64,{base64.b64encode(buf.getvalue()).decode("ascii")}">{marks}</div>')
    if note:
        body += (f'<div class="big" style="font-size:{"2.4vw" if len(note) < 130 else "1.9vw"};margin-top:1.4vw">'
                 + (f'<span style="color:#ffd54a">{label} {out["pick"]}.</span> ' if out and out["pick"] else "") + html.escape(note) + '</div>')
    return _screen(body, True)


def _hello():
    rows = (("Мой ход", "Ева, загадывай"), ("Загадал другой", "Ева, загадано …"), ("Все выложили карты", "Ева, угадывай"),
            ("Карты вскрыли", "Ева, объясни свою карту"), ("Итог круга", "Ева, угадали двое"),
            ("Закончить", "Ева, выходим из игры"))
    return _screen('<div class="big" style="font-size:8vw;margin-bottom:3vw">Имаджинариум</div>' + "".join(
        f'<div style="font-size:3vw;margin:.7vw"><span class="dim">{a}:</span> «{b}»</div>' for a, b in rows), False)


def _cards(out):
    return "; ".join(f"{c['n']} - {c['what']}" + (f" (№{c['printed']})" if c["printed"] else "") for c in out["cards"])


def _diary(line):
    STATE["diary"].append("- " + line)
    STATE["moved"] = time.time()


def _start(r):
    """A new game. The eyes and the paid API are checked before the first move, not in the middle of it."""
    STATE.update(riddle="", at=0.0, mine=None, vote=None, table=None, diary=[], moved=time.time(), said="", **{"await": 0.0})
    cost.check()
    blind = []
    for which in ("hand", "table"):
        try:
            frame(which)
        except Blind as e:
            blind.append(str(e))
    r["_show"] = _hello()
    if blind:                                   # the table's phone may be off until the first «угадывай»
        return "Играем! Только " + " ".join(b[0].lower() + b[1:] for b in blind), "новая игра, но " + " ".join(blind)
    return ("Играем! Свои карты и стол вижу. Мой ход - скажите: Ева, загадывай. Чужой - Ева, загадано, и саму фразу.",
            "началась новая партия в Имаджинариум, ты одна из игроков; ходы делаются сами по командам "
            "«загадывай», «загадано ...», «угадывай»")


def run(r, person):
    """A command from parse() -> (what she says, (tool, input, result) for the history). The page goes in r["_show"].
    Never raises: a failed move is told, not handed to Claude with the whole conversation."""
    action, riddle = r.get("action"), r.get("query") or ""
    if action == "await":                       # Telegram; aloud the dialog waits for the phrase (wait_riddle)
        return "Какая фраза загадана? Скажи: Ева, загадано - и саму фразу.", None
    inp = {"action": action} | ({"riddle": riddle} if riddle else {})
    try:
        # the one way past the switch («Ева, будь умницей, загадывай»), for a family voice
        with cost.forced(bool(r.get("_smart")) and person.known):
            say, result = _move(action, riddle, r, on_tv=person.channel == "voice")
        if action not in ("stop", "hide"):
            STATE["said"] = say
    except cost.PaidOff:
        return PAID_OFF, None
    except cost.OverBudget:
        return OVER, None
    except Blind as e:
        return str(e), None
    except Exception as e:                      # the API, a broken answer
        log(f"imaginarium {action} failed: {e!r}")
        return "Что-то я не разобралась с картами. Повтори, пожалуйста.", None
    finally:
        _keep()
    return say, ("imaginarium", inp, result)


TOLD = {"none": "Запомнила. В следующий раз загадаю попроще.", "all": "Запомнила. В следующий раз загадаю похитрее.",
        "some": "Отлично, в самый раз! Так и буду загадывать."}


def _result(kind, words):
    """The round's outcome into the diary, as it was said: the next moves read it. Said again - the last word counts."""
    mine, vote = STATE["mine"], STATE["vote"]
    if kind == "vote":
        head = f"- how your vote for «{vote[0]['card']['what']}» to «{vote[1]}» ended: "
        say = "Жаль! Запомнила." if re.search(r"\bне\b|неправ|неверно|мимо|ошиблась|промахнулась|никто", words) else "Ура! Запомнила."
    elif mine["role"] == "make":
        level = _level(words)
        head = f"- how your riddle «{mine['riddle']}» ended: "
        words += {"none": " (nobody found your card: too dark)", "all": " (everybody found it: too plain)",
                  "some": " (some found it: the right distance)"}[level]
        say = TOLD[level]
    else:
        head, say = f"- the votes for your added card «{mine['what']}» to «{mine['riddle']}»: ", "Запомнила."
    STATE["diary"] = [x for x in STATE["diary"] if not x.startswith(head)]
    _diary(head[2:] + words)
    log(f"imaginarium: {STATE['diary'][-1]}")
    return say, "итог круга записан в память партии: " + words


def _mine(out, riddle, role):
    """Her card of this round, off to the table. role: make (she is the storyteller) | put."""
    c = out["card"]
    STATE["mine"] = {"what": c["what"], "printed": c["printed"], "why": out["why"], "riddle": riddle, "role": role,
                     "seen": None}


def shoots(r):
    """Does this command take shots of the table? Then she says when they are made (SHOT_SAY, dialog.local): the phone
    was held over the table for the 12 s of her thinking, though the shots had taken 0.7 (2026-12-12)."""
    if r.get("action") == "card":
        return bool(STATE["mine"] and not STATE["mine"]["seen"] and not STATE["table"])
    return r.get("action") == "guess" and bool(r.get("query"))


SHOT_SAY = profile.tune("imaginarium.shot_say", "Угу.")      # unobtrusive: «Снято, думаю» was too much of a phrase


def _move(action, riddle, r, on_tv=False):
    def seen(jpg):                              # the table on the TV at once, while she thinks
        if r.get("_shot"):
            r["_shot"].set()
        if on_tv:
            from core import screen
            # over the last page, not instead of it: a move that fails must not leave «Думаю…» on the TV for good
            screen.present(dict(_picture(jpg, riddle, note="Думаю…"), home=False, idle=40))

    if action == "start":
        return _start(r)
    if action == "again":
        return STATE["said"] or "Мне пока нечего повторить.", "повторила: " + STATE["said"]
    if action == "hide":
        from core import screen
        screen.leave()
        return None, "экран игры убран по просьбе, партия помнится, следующий ход вернёт его"
    if action == "stop":
        from core import screen
        STATE.update(riddle="", at=0.0, mine=None, vote=None, table=None, diary=[], moved=0.0, said="", **{"await": 0.0})
        screen.leave()
        return "Хорошо, игру закрыла. Спасибо, было весело!", "партия закончена, экран игры закрыт"
    if action == "result":
        words = " ".join(riddle.lower().split())
        kind = _outcome(words) or (STATE["mine"] and "card") or (STATE["vote"] and "vote")      # Claude's tool: any words
        return _result(kind, words) if kind else ("Ещё ничего не загадано.", "круга не было")
    if action == "vote" and not STATE["vote"]:
        action = "card"                         # «почему ты её выбрала» after her own riddle: about her card
    if action == "vote":
        out, riddle = STATE["vote"]
        r["_show"] = _picture(out["jpg"], riddle, out, out["why"])
        return out["why"], f"объяснила, почему к «{riddle}» выбрала на столе карту {out['pick']}. {out['why']}"
    if action == "ask":                         # from the round's shot: the phone lies on the table by now
        if not STATE["table"]:
            return "Я ещё не видела стол в этом круге. Скажите: Ева, угадывай.", "снимка стола в этом круге нет"
        answer, out = _question(riddle)
        STATE["moved"] = time.time()
        r["_show"] = _picture(out["jpg"], STATE["vote"][1] if STATE["vote"] else STATE["mine"]["riddle"], out, answer)
        return answer, f"ответила по снимку стола: {answer}"
    if action == "card":
        mine = STATE["mine"]
        if not mine:
            return "Моей карты на столе в этот раз нет.", "своей карты в этом круге не было"
        riddle = mine["riddle"]
        if not mine["seen"]:                    # she was the storyteller, or did not see it when she guessed
            out = look("find", riddle, seen)
            if not out["card"]:
                return ("Своей карты на снимке стола не вижу. Покажите стол ещё раз и скажите: Ева, угадывай." if STATE["table"] else
                        "Своей карты на столе не вижу. Когда все карты вскроете, покажите мне стол и скажите: Ева, объясни свою карту.",
                        "своей карты на столе не увидела, ничего не выдала")
            mine["seen"] = STATE["table"] = out
        n = mine["seen"]["pick"]
        STATE["moved"] = time.time()
        r["_show"] = _picture(mine["seen"]["jpg"], riddle, mine["seen"], mine["why"], "Моя карта")
        return (f"Моя карта на столе - номер {n}. {mine['why']}",
                f"показала на столе свою карту {n} ({mine['what']}) к «{riddle}» и объяснила: {mine['why']}")
    if time.time() - STATE["moved"] > GAME_S:
        STATE["diary"] = []
    if action == "make":
        out = look("make", riddle)              # here "riddle" is the cell's condition, mostly none
        if not out["card"]:
            return "Не вижу своих карт. Поправьте их перед камерой.", "карт в кадре нет"
        n, phrase = out["pick"], out["riddle"].strip(" «»\"'.")
        _diary(f"you were the storyteller: «{phrase}» for the card «{out['card']['what']}»")
        STATE.update(riddle="", vote=None, table=None)
        _mine(out, phrase, "make")
        r["_show"] = _words(phrase, n, "моя карта")
        return (f"Загадываю: {phrase}{'' if phrase[-1:] in '?!…' else '.'} Моя карта - номер {n}.",
                f"Ты загадала «{phrase}», карта {n}: {out['card']['what']}. Почему: {out['why']} "
                f"Твои карты: {_cards(out)}. Что на карте и почему - не выдавай, пока карты не вскрыли.")
    if not riddle:
        return "Не знаю, что загадано. Скажите: Ева, загадано, и саму фразу.", "фраза не названа"
    STATE.update(riddle=riddle, at=time.time())
    if action == "put":                         # the riddle is said: everybody adds a card of their hand to it
        out = look("put", riddle)
        if not out["card"]:
            return "Не вижу своих карт. Поправьте их перед камерой.", "карт в кадре нет"
        n = out["pick"]
        _diary(f"another's «{riddle}»: you added your card «{out['card']['what']}»")
        STATE.update(vote=None, table=None)
        _mine(out, riddle, "put")
        r["_show"] = _words(riddle, n, "от меня карта")
        return (f"От меня карта номер {n}. Когда все выложат, скажите: Ева, угадывай.",
                f"К загаданному «{riddle}» ты подложила свою карту {n}: {out['card']['what']}. Почему: {out['why']} "
                f"Твои карты: {_cards(out)}. Не выдавай, какая карта твоя, пока не вскрыли.")
    # «угадывай»: her hand has no part in it, an empty table is said to be empty
    if STATE["mine"] and not _like(STATE["mine"]["riddle"], riddle):
        STATE["mine"] = None                    # a riddle nobody told her to add a card to: her last card is of another round
    out = look("guess", riddle, seen)
    if not out["card"]:
        return "Не вижу карт на столе. Разложите их в ряд, уберите руки и скажите ещё раз: Ева, угадывай.", "карт на столе не видно"
    n, mine = out["pick"], STATE["mine"]
    _diary(f"another's «{riddle}»: on the table you voted for «{out['card']['what']}»")
    STATE.update(vote=(out, riddle), table=out)
    if mine and any(c["n"] == out["mine"] for c in out["cards"]):
        mine["seen"] = dict(out, pick=out["mine"])
    r["_show"] = _picture(out["jpg"], riddle, out, out["why"])
    return (f"Думаю, это карта номер {n}. {out['why']}",
            f"Загадано «{riddle}». Ты выбрала на столе карту {n}: {out['card']['what']}. Почему: {out['why']} На столе: {_cards(out)}. "
            "Стол снят, в этом круге на него больше не смотри: на вопросы о картах отвечает imaginarium с action ask.")
