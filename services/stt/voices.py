"""The voice base, on the hub: who is speaking. CAM++ prints of the family's
voices in Postgres (assistant_memory), matched here; unknown voices gather in
stable "гость-N" clusters; voices learnt from life, from «запомни мой голос»
and from the speakers corrected on the admin page - all in one place.

Moved from the Station's brain (app/voices.py, files in /var/lib/eva/voices)
2026-11-24 (docs/EAR-PLAN.md, stage 1): the Station only hears, every decision
about the sound is made on the hub. Same thresholds, same rules.

Tables (created by the owner once, see SCHEMA):
  voice_prints (speaker, emb, source enroll|correction|auto|cluster|self, ...)
  voice_guests (name, embs, count, first, last)
  voice_people (name, aliases, family): the household's names, sent by the
      brain at its start (the household profile is private, on the Station)
"""
import json
import os
import re
import threading
import time

import numpy as np

SCHEMA = """
CREATE TABLE IF NOT EXISTS voice_prints (
    id bigserial PRIMARY KEY, speaker text NOT NULL, emb real[] NOT NULL,
    source text NOT NULL, audio text, utterance_id bigint, created_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS voice_prints_speaker ON voice_prints (speaker);
CREATE TABLE IF NOT EXISTS voice_guests (
    name text PRIMARY KEY, embs jsonb NOT NULL, count int NOT NULL DEFAULT 1,
    first timestamptz NOT NULL DEFAULT now(), last timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS voice_people (
    name text PRIMARY KEY, aliases text[] NOT NULL DEFAULT '{}', family boolean NOT NULL DEFAULT true);
GRANT SELECT, INSERT, UPDATE, DELETE ON voice_prints, voice_guests, voice_people TO assistant;
GRANT USAGE ON SEQUENCE voice_prints_id_seq TO assistant;
"""


def tune(key, default):
    """EVA_<KEY> from the environment, else the value measured here."""
    v = os.environ.get("EVA_" + key.upper().replace(".", "_"))
    return default if v is None else type(default)(v)


AUTO_MAX, AUTO_MIN_SEC, AUTO_MIN_SIM, AUTO_MIN_LEAD = 30, 2.0, 0.6, 0.2
# ... and the prints a person vouched for must say the same by themselves: a learnt print drew the next one like it, and
# in two weeks 21 of the 29 learnt prints of one voice were ones they would not have signed - a video's narrator among
# them, who was then signed as her 56 times of 63 (2026-12-30)
AUTO_OWN_LEAD = tune("voices.auto_own_lead", 0.12)
# a voice marked «-» on the admin page (a video, the TV, a neighbour) is not listened to any more: a phrase as like it as
# IGNORE_SIM and IGNORE_LEAD nearer to it than to any vouched family print is nobody's. Before, the mark took away that
# one phrase only, and the next one of the same video was signed again (the user, 2026-12-30). Two marks caught the
# narrators of 149 phrases of three weeks; at .60 without a lead they took the family's own talk as well
IGNORE = "ignore"
IGNORE_SIM, IGNORE_LEAD = tune("voices.ignore_sim", 0.73), tune("voices.ignore_lead", 0.10)
# a voice is not signed on a phrase lower than it ever goes (pitch.py): the 3rd percentile of its corrected phrases less
# LOW_PAD; fewer than LOW_MIN phrases - no limit. No upper limit: a raised voice goes high (the user, 2026-12-30)
LOW_MIN, LOW_PAD = 10, 0.05
THRESHOLD = tune("voices.threshold", 0.5)
# over the next known voice (profiles cross at up to 0.49). 0.1 -> 0.12 (todo 2, 2026-12-05): on the
# 180 phrases corrected on the admin page (30 days) 0.1 named 102 right, 2 wrong (Лиза for Соня),
# 0.12 - 90 right, none wrong; the sisters' prints are 0.62-0.67 to each other
ID_MARGIN = tune("voices.margin", 0.12)
# A second look at a phrase the rule above leaves unsigned, since 2026-12-30: the plain cosine is ruled by the room and
# the loudness, so who of the family it is is told after whitening - the prints seen through how much ONE person's prints
# vary (_told): EYE_LEAD ahead there, and EYE_GATE by the plain likeness. Only for the voices named in EVA_VOICES_EYE_FOR
# (the hub's admin.env, not in git; empty - nobody): for everybody it was wrong. On 202 clean corrected clips it signed
# nobody wrong, yet of a day of the ear every fifth new «Иван» said «я сделала» (every eleventh by the rule above) - what
# the plain rule leaves of his is mixes; and the little one's new names agreed with the phrases around them 10 times of
# 34. A voice goes on that list when it passes both checks: AI/tools/voice-bench/who_rule_live.py.
EYE_FOR = {n.strip() for n in tune("voices.eye_for", "").split(",") if n.strip()}
EYE_GATE, EYE_LEAD = tune("voices.eye_gate", 0.56), tune("voices.eye_lead", 0.12)
EYE_TOP, EYE_SHRINK = 5, 0.2       # a person = the mean of the 5 nearest prints; the share of the plain space kept
LOW_THRESHOLD, LOW_MARGIN = tune("voices.low_threshold", 0.42), tune("voices.low_margin", 0.15)   # a weaker match (another room) with a clear lead
SHORT_SEC, SHORT_MIN = tune("voices.short_sec", 1.5), tune("voices.short_min", 0.7)     # a phrase shorter than this needs a strong match to be named
CLAIM_MIN = tune("voices.claim_min", 0.38)         # «запомни мой голос, я Иван» from a voice this close to Иван: a refresh
ENROLL_MATCH = tune("voices.enroll_match", 0.55)   # an enrollment sample / a guest cluster like the introduction phrase
# an enrollment sample must be closer to the introduction phrase than to anybody
# else's profile by this much. Not an absolute "like another voice" cap (was 0.5):
# sisters are 0.62-0.67 to each other, so the younger one's samples were all
# thrown away as the elder's and she could not be enrolled (2026-11-24)
ENROLL_LEAD = tune("voices.enroll_lead", 0.05)
CLUSTER_MATCH = tune("voices.cluster_match", 0.62)
# a family voice on top keeps its name when a stranger's profile is this far behind; the full ID_MARGIN is for the
# family between themselves (the sisters). Family clips marked «-» on the admin page became one-print strangers as close
# as the voice itself: «Неизвестный 200», a phrase of 2026-12-03, took 66 family phrases in 5 days, 423 were lost in all,
# Иван 0.71 vs a stranger 0.63 was «too close» (2026-12-15). On the 183 corrected clips: family named 57 -> 69, none wrong.
STRANGER_LEAD = tune("voices.stranger_lead", 0.05)
# a stranger known by ONE phrase counts this much less against everybody: 15 family-like phrases marked «-» in one
# evening (2026-12-03) stood in the way of 6244 of the 10885 phrases not recognised in a week, a new enrollment did not
# help (a child 0.77, such a stranger 0.73 - «не узнала голос», 2026-12-30). On the 238 corrected clips 0.08: family
# lost 68 -> 48, strangers taken for family 1 -> 5 of 25; with these strangers dropped altogether 9 of 25.
ONE_PRINT = tune("voices.one_print", 0.08)
# ... and one this like the family is no rival at all: most likely it is that very person, badly heard and marked «-»
# (the user, 2026-12-30: another known voice ahead is a fair check, an unknown one is not). The one-phrase strangers of
# 2026-12-03 are 0.64-0.85 like the family, the real strangers 0.43-0.52. It stays in the base and counts again with
# its second phrase.
GHOST = tune("voices.ghost", 0.65)
# A number of its own («Неизвестный N») is only for one speaker who is strongly unlike the family (the user,
# 2026-12-30). Family phrases of 2 s and more: 0 of 128 under 0.45; the lasting strangers' median is 0.43-0.45.
# One speaker: the two halves of the phrase are alike (hear / stt_server one_voice), so it has to be long enough.
NEW_LIKE = tune("voices.new_like", 0.45)
NEW_SEC = tune("voices.new_sec", 3.0)
FIRST_GUEST = 1000    # the numbers under the strict rule start here: an old «Неизвестный 107» of the journal is another
KIN_MIN = tune("voices.kin_min", 0.6)     # kin(): this like a family voice
CLUSTER_MAX_EMB = 10
CLUSTER_MIN_SEC = tune("voices.cluster_min_sec", 1.2)       # short shouts are not clustered
ENROLL_SECONDS = 60
SELF = "Ева"                    # her own voice (source "self"): echo, not a person


# A voice named on the admin page as somebody outside the family: «Неизвестный1»,
# «Гость 2». It gets a profile of its own (so it is not taken for a family voice
# again - a stranger on a speakerphone was "Ivan", 2026-11-25), but it is never
# family: not "known", not in the memory, no personal data.
STRANGER = re.compile(r"^\s*(неизвестн\w*|незнаком\w*|гость|чужой)[\s_-]*\d*\s*$", re.I)


def is_stranger(name):
    return bool(name) and bool(STRANGER.match(name))


def _unit(e):
    e = np.asarray(e, dtype=np.float32)
    return e / (np.linalg.norm(e) + 1e-9)


def log(*a):
    print(time.strftime("%H:%M:%S"), "voices:", *a, flush=True)


class VoiceBase:
    def __init__(self, dsn):
        self.dsn = dsn
        self.lock = threading.Lock()
        self.conn = None
        self.profiles = {}            # name -> [emb]: enroll + correction + cluster prints
        self.auto = {}                # name -> [(id, emb)]: learnt from recognised phrases, newest last
        self.clusters = {}            # "гость-N" -> {"embs", "count", "first", "last"}
        self.self_ = []               # her own voice
        self._ghost, self._ghost_key = set(), None
        self.pitch_of = None          # clip -> Hz (pitch.of_clip), set by the server; None - no limits
        self.ignored = []             # [emb]: the voices marked «-»
        self.lowest = {}              # name -> the lowest pitch of that voice
        self._eye, self._eye_raw, self._eye_rev, self.rev = None, None, -1, 0      # lens(); rev: the prints changed
        self.people = {}              # name -> {"aliases": set, "family": bool}
        self.enroll = {"name": None, "embs": [], "until": 0.0}
        self.next_guest = FIRST_GUEST
        self.pruned = 0.0
        self.loaded = False

    # --- the base ---
    def db(self):
        import psycopg
        if self.conn is None or self.conn.closed:
            self.conn = psycopg.connect(self.dsn, autocommit=True, connect_timeout=5)
        return self.conn

    def _exec(self, sql, args=()):
        """A write; the base away -> logged, the voice stays in memory till a restart."""
        try:
            return self.db().execute(sql, args)
        except Exception as e:
            log("db write:", e)
            self.conn = None
            return None

    def load(self):
        with self.lock:
            c = self.db()
            self.profiles, self.auto, self.self_, self.ignored = {}, {}, [], []
            self.rev += 1
            rows = c.execute("SELECT id, speaker, emb, source, audio FROM voice_prints ORDER BY id").fetchall()
            old = self.superseded(rows)
            if old:
                log(f"prints of a corrected correction, not used: {sorted(old)}")
            for pid, spk, emb, src, _ in rows:
                if pid in old:
                    continue
                e = _unit(emb).tolist()
                if src == "self":
                    self.self_.append(e)
                elif src == IGNORE:
                    self.ignored.append(e)
                elif src == "auto":
                    self.auto.setdefault(spk, []).append((pid, e))
                else:
                    self.profiles.setdefault(spk, []).append(e)
            self.clusters = {n: {"embs": embs, "count": cnt, "first": f.timestamp(), "last": l.timestamp()}
                             for n, embs, cnt, f, l in c.execute("SELECT name, embs, count, first, last FROM voice_guests")}
            self.people = {n: {"aliases": {a.lower() for a in al}, "family": fam}
                           for n, al, fam in c.execute("SELECT name, aliases, family FROM voice_people")}
            self._drop_ignored()
            self._pitches([(r[1], r[4]) for r in rows if r[3] == "correction" and r[4] and r[0] not in old])
            self.loaded = True
        log(f"loaded: {', '.join(f'{k} {len(v)}+{len(self.auto.get(k, []))}' for k, v in self.profiles.items())}; "
            f"guests {len(self.clusters)}, self {len(self.self_)}, ignored {len(self.ignored)}")

    def _pitches(self, clips):
        """clips: [(voice, its corrected clip)] -> how low each family voice goes."""
        got = {}
        for name, audio in clips if self.pitch_of else ():
            hz = self.pitch_of(audio) if self.family(name) else None
            if hz:
                got.setdefault(name, []).append(hz)
        self.lowest = {k: round(float(np.percentile(v, 3)) * (1 - LOW_PAD)) for k, v in got.items() if len(v) >= LOW_MIN}
        if self.lowest:
            log("never lower than: " + ", ".join(f"{k} {a} Hz" for k, a in self.lowest.items()))

    def fits(self, name, hz):
        """Can this voice be that low? Yes when either is not known."""
        return hz is None or hz >= self.lowest.get(name, 0)

    @staticmethod
    def superseded(rows):
        """Ids of the correction prints a later correction of the same clip gave to another voice: the last
        word of the person counts. Both were used before: a phrase marked «-» (a new «Неизвестный N») and
        then given its real name was equally like both, so that voice was «too close, not recognised» for
        three days - half of his phrases (2026-12-09 .. 12-12). The rows stay in the base.
        rows: (id, speaker, emb, source, audio), by id."""
        last = {}
        for _, spk, _, src, audio in rows:
            if src == "correction" and audio:
                last[audio] = spk
        gone = {pid for pid, spk, _, src, audio in rows if src == "correction" and audio and last[audio] != spk}
        # a clip marked «-» and then given its name is not ignored; named and then marked «-» is
        mark = {audio: pid for pid, _, _, src, audio in rows if src in ("correction", IGNORE) and audio}
        kind = {pid: src for pid, _, _, src, _ in rows}
        gone |= {pid for pid, _, _, src, audio in rows if src in ("correction", IGNORE) and audio
                 and kind[mark[audio]] != src}
        # a stranger left with no mark of a person: its guest group's prints came in with that mark, so they go too
        lost = {spk for pid, spk, *_ in rows if pid in gone and is_stranger(spk)} \
            - {spk for pid, spk, _, src, _ in rows if src == "correction" and pid not in gone}
        return gone | {pid for pid, spk, *_ in rows if spk in lost}

    def _add_print(self, speaker, emb, source, audio=None, utterance_id=None):
        r = self._exec("INSERT INTO voice_prints (speaker, emb, source, audio, utterance_id) VALUES (%s,%s,%s,%s,%s)"
                       " RETURNING id", (speaker, [float(x) for x in emb], source, audio, utterance_id))
        return r.fetchone()[0] if r else None

    def _save_guest(self, g):
        c = self.clusters[g]
        self._exec("INSERT INTO voice_guests (name, embs, count, first, last) VALUES (%s,%s,%s,to_timestamp(%s),to_timestamp(%s))"
                   " ON CONFLICT (name) DO UPDATE SET embs = EXCLUDED.embs, count = EXCLUDED.count, last = EXCLUDED.last",
                   (g, json.dumps(c["embs"]), c.get("count", 1), c.get("first", time.time()), c.get("last", time.time())))

    def _drop_guests(self, names):
        if names:
            self._exec("DELETE FROM voice_guests WHERE name = ANY(%s)", (list(names),))

    # --- the household's names ---
    def set_people(self, people):
        """[{name, aliases, family}] from the brain (its private profile)."""
        with self.lock:
            for p in people:
                self.people[p["name"]] = {"aliases": {a.lower() for a in p.get("aliases", [])},
                                          "family": bool(p.get("family", True))}
                self._exec("INSERT INTO voice_people (name, aliases, family) VALUES (%s,%s,%s) ON CONFLICT (name)"
                           " DO UPDATE SET aliases = EXCLUDED.aliases, family = EXCLUDED.family",
                           (p["name"], sorted(self.people[p["name"]]["aliases"]), self.people[p["name"]]["family"]))

    def same_person(self, prof, name):
        n = name.lower()
        return n == prof.lower() or n in self.people.get(prof, {}).get("aliases", set())

    def _profile_for(self, name):
        """The voice profile a name means: an existing one, or a new one for a
        family member with no voice yet; None for guests and the like."""
        own = next((p for p in self.profiles if self.same_person(p, name)), None)
        if own:
            return own
        if is_stranger(name):
            return name.strip()               # a stranger's own profile, never family
        fam = next((p for p, v in self.people.items() if v["family"] and self.same_person(p, name)), None)
        return fam

    def family(self, prof):
        """A family voice (a stranger's profile is not)."""
        return not is_stranger(prof)

    # --- matching ---
    def _one_phrase(self, name):
        return is_stranger(name) and len(self.profiles.get(name, ())) + len(self.auto.get(name, ())) == 1

    def _ghosts(self):
        """The one-phrase strangers so like a family voice that they are most likely that person (GHOST)."""
        key = tuple((k, len(v), len(self.auto.get(k, ()))) for k, v in self.profiles.items())
        if self._ghost_key != key:
            one = [k for k in self.profiles if self._one_phrase(k)]
            fam = [p for k, v in self.profiles.items() if self.family(k) for p in v]
            F = np.asarray(fam, dtype=np.float32)
            self._ghost = {k for k in one if fam and self.profiles[k]
                           and float((F @ np.asarray(self.profiles[k][0], dtype=np.float32)).max()) >= GHOST}
            self._ghost_key = key
        return self._ghost

    def _voices(self, ghosts=False):
        """Every print of a person: the honest ones and the learnt ones; `ghosts` - with _ghosts() too."""
        out = () if ghosts else self._ghosts()
        return {k: list(v) + [e for _, e in self.auto.get(k, [])] for k, v in self.profiles.items() if k not in out}

    def _less(self, name):
        """What is taken off a voice's likeness: a stranger with one print only (ONE_PRINT)."""
        return ONE_PRINT if self._one_phrase(name) else 0.0

    def _best(self, emb, groups, raw=False):
        best, sim = None, -1.0
        for name, embs in groups:
            less = 0.0 if raw else self._less(name)
            for p in embs:
                s = float(np.dot(emb, np.asarray(p, dtype=np.float32))) - less
                if s > sim:
                    best, sim = name, s
        return best, sim

    def _own(self, E, skip_same=None):
        """E (n x 192, unit rows) -> the best similarity of each to a family print a person vouched for."""
        P = [p for k, v in self.profiles.items() if self.family(k) for p in v]
        if not P:
            return np.full(len(E), -1.0)
        S = E @ self._rows(P).T
        if skip_same:
            S[S >= skip_same] = -1.0
        return S.max(1)

    def _strange(self, E):
        """E (n x 192, unit rows) -> which of them are a voice marked «-» (IGNORE_SIM). Called with the lock held."""
        if not self.ignored:
            return np.zeros(len(E), bool)
        s = (E @ self._rows(self.ignored).T).max(1)
        return (s >= IGNORE_SIM) & (s >= self._own(E) + IGNORE_LEAD)

    def _drop_ignored(self):
        """The learnt prints that are an ignored voice's are not used; the rows stay in the base."""
        for k, v in self.auto.items():
            if v and self.ignored:
                bad = self._strange(self._rows([e for _, e in v]))
                if bad.any():
                    log(f"{k}: {int(bad.sum())} learnt prints are an ignored voice's, not used")
                    self.auto[k] = [x for x, b in zip(v, bad) if not b]
        self.rev += 1

    def ignore(self, emb, audio=None, utterance_id=None, dur=0.0):
        """«-» on the admin page: this voice is not listened to any more. -> False: too short to tell a voice by, or
        plainly one of the family (then only this phrase is taken away)."""
        e = _unit(emb).round(6)
        with self.lock:
            own = float(self._own(e[None], 0.97)[0])       # not the phrase itself: it may have been given a name before
            if dur < SHORT_SEC or own >= IGNORE_SIM:
                log(f"marked «-», the voice is not ignored: {dur:.1f} s, a family voice {own:.2f}")
                return False
            self._add_print("-", e.tolist(), IGNORE, audio, utterance_id)
        self.load()                                        # its print under a name goes (superseded), learnt ones too
        log(f"a voice to ignore: {audio}, {dur:.1f} s, a family voice {own:.2f}; {len(self.ignored)} of them")
        return True

    def rank(self, emb, top=6, hz=None):
        """[[voice, similarity]] best first, strangers' profiles too, every print of theirs: for the brain's
        question «is it surely an adult», where which of the two adults it is does not matter."""
        emb = _unit(emb)
        with self.lock:
            voices = self._voices(ghosts=True)
            if self._strange(emb[None])[0]:
                return []
        # raw: the adults' switch costs money, there a one-phrase stranger counts in full
        best = sorted(((self._best(emb, [(k, v)], raw=True)[1], k) for k, v in voices.items() if v and self.fits(k, hz)),
                      reverse=True)
        return [[k, round(s, 3)] for s, k in best[:top]]

    def nearest(self, emb, hz=None):
        """The closest family voice whatever the rules say: (label, sim, lead over the next).
        For a phrase left "unknown" (one short word): the listeners may take it as a guess. The lead is 0 - no guess -
        for a voice that is never that low, and when the whitened prints name another one (2026-12-30: the
        little one was guessed as her sister, 0.66 +0.09, while they said it was her)."""
        emb = _unit(emb)
        with self.lock:
            voices = self._voices()
            told = self._told(emb[None])
            strange = self._strange(emb[None])[0]
        name, sim = self._best(emb, voices.items())
        if name is None:
            return None, 0.0, 0.0
        if strange or not self.fits(name, hz) or (told and name in told[0][2] and told[0][0] != name):
            return name, sim, 0.0
        _, second = self._best(emb, ((k, v) for k, v in voices.items() if k != name))
        return name, sim, sim - max(second, 0.0)

    def kin(self, emb, hz=None):
        """Surely one of the family, though not told which: the family voices it may be, the nearest first; [] when a
        stranger is as near. For a question whose answer is the same whoever of them asks (user, 2026-12-30: «где
        папа» must work whichever of the sisters weighs more)."""
        emb = _unit(emb)
        with self.lock:
            best = {k: self._best(emb, [(k, v)])[1] for k, v in self._voices().items() if v}
            if self._strange(emb[None])[0]:
                return []
        fam = sorted(((s, k) for k, s in best.items() if self.family(k)), reverse=True)
        if not fam or fam[0][0] < KIN_MIN or not self.fits(fam[0][1], hz) \
                or fam[0][0] - max((s for k, s in best.items() if not self.family(k)), default=-1.0) < STRANGER_LEAD:
            return []
        return [k for s, k in fam if fam[0][0] - s < ID_MARGIN and self.fits(k, hz)]

    def _near_other(self, emb, name):
        e = np.asarray(emb, dtype=np.float32)
        return max((float(e @ np.asarray(p, dtype=np.float32)) - self._less(k) for k, v in self.profiles.items()
                    if k != name and k not in self._ghosts() for p in v), default=0.0)

    def self_sim(self, emb):
        e = _unit(emb)
        return max((float(e @ np.asarray(p, dtype=np.float32)) for p in self.self_), default=0.0)

    def prune(self):
        """Guest clusters that are noise: one phrase heard more than a day ago,
        a rare voice (< 5 phrases) not heard for a month, and a family voice
        that was not recognised then - the profiles know it now."""
        now, drop = time.time(), []
        for g, c in self.clusters.items():
            age = now - c.get("last", 0)
            if (c.get("count", 1) <= 1 and age > 86400) or (c.get("count", 1) < 5 and age > 30 * 86400):
                drop.append((g, "old"))
                continue
            sims = sorted(((float(np.mean([max(float(np.dot(np.asarray(e, dtype=np.float32), np.asarray(p, dtype=np.float32)))
                                                 for p in ps) for e in c["embs"]])), k)
                           for k, ps in self.profiles.items() if ps), reverse=True)
            if sims and sims[0][0] >= LOW_THRESHOLD and (len(sims) < 2 or sims[0][0] - sims[1][0] >= LOW_MARGIN):
                drop.append((g, f"family voice {sims[0][1]} {sims[0][0]:.2f}"))
        for g, _ in drop:
            del self.clusters[g]
        self._drop_guests(g for g, _ in drop)
        if drop:
            log(f"guest clusters pruned: {len(drop)} ({sum(w == 'old' for _, w in drop)} old), left {len(self.clusters)}")
        self.pruned = now

    def _learn(self, name, emb, sim, second, dur, audio=None):
        """A long phrase recognised beyond doubt adds its print (the newest
        AUTO_MAX per person): recognition follows the rooms and distances."""
        if dur < AUTO_MIN_SEC or sim < AUTO_MIN_SIM or sim - second < AUTO_MIN_LEAD or sim > 0.97:
            return
        own = {k: float((self._rows(v) @ emb).max()) for k, v in self.profiles.items() if v}
        if own.get(name, -1.0) - max((s for k, s in own.items() if k != name), default=-1.0) < AUTO_OWN_LEAD:
            return
        pid = self._add_print(name, emb.tolist(), "auto", audio)
        lst = self.auto.setdefault(name, [])
        lst.append((pid, emb.tolist()))
        self.rev += 1
        old = lst[:-AUTO_MAX]
        del lst[:-AUTO_MAX]
        if old:
            self._exec("DELETE FROM voice_prints WHERE id = ANY(%s)", ([i for i, _ in old if i],))

    def sims(self, emb):
        """-> (similarity to her own voice, best similarity to a family voice):
        the echo check (the family's honest prints, as the ear had them)."""
        e = _unit(emb)
        with self.lock:
            fam = max((float(e @ np.asarray(p, dtype=np.float32)) for k, v in self.profiles.items()
                       if self.family(k) for p in v), default=0.0)
        return round(self.self_sim(e), 3), round(fam, 3)

    def who(self, emb):
        """The family member this voice clearly is (best >= THRESHOLD, ID_MARGIN ahead), or None."""
        best = self.ranked(emb)
        with self.lock:
            if self._strange(_unit(emb)[None])[0]:
                return None
        if not best or best[0][0] < THRESHOLD or (len(best) > 1 and best[0][0] - best[1][0] < ID_MARGIN):
            return None
        return best[0][1]

    def ranked(self, emb):
        """[(similarity, profile)] best first, over the honest prints."""
        e = _unit(emb)
        with self.lock:
            return sorted(((max(float(e @ np.asarray(p, dtype=np.float32)) for p in v), k)
                           for k, v in self.profiles.items() if v), reverse=True)

    def _second(self, name, best):
        """best: {voice: its best similarity} -> (the next voice `name` must lead by the full margin: any for a
        stranger, the family's own for a family voice; the best stranger's profile, which a family voice leads by
        STRANGER_LEAD only - or -1)."""
        fam = self.family(name)
        others = [(s, self.family(k)) for k, s in best.items() if k != name]
        second = max((s for s, f in others if f or not fam), default=-1.0)
        guard = max((s for s, f in others if not f), default=-1.0) if fam else -1.0
        return second, guard

    def _leads(self, name, sim, best, need):
        second, guard = self._second(name, best)
        return sim - second >= need and sim - guard >= STRANGER_LEAD, max(second, guard)

    def lens(self):
        """The family's prints seen through the whitening: (names, matrix, centre, prints, whose), or None - fewer than
        two voices with EYE_TOP prints. Called with the lock held; kept until the prints change."""
        if self._eye_rev != self.rev:
            fam = {k: v for k, v in self._voices().items() if self.family(k) and len(v) >= EYE_TOP}
            self._eye = self._eye_raw = None
            if len(fam) >= 2:
                names = sorted(fam)
                P = [self._rows(fam[k]) for k in names]
                n = P[0].shape[1]
                W = sum((p - p.mean(0)).T @ (p - p.mean(0)) / len(p) for p in P) / len(P)
                W = (1 - EYE_SHRINK) * W + EYE_SHRINK * np.trace(W) / n * np.eye(n)
                w, Q = np.linalg.eigh(W)
                A = (Q @ np.diag(w ** -0.5) @ Q.T).astype(np.float32)
                m = np.stack([p.mean(0) for p in P]).mean(0)
                self._eye_raw = np.concatenate(P)
                self._eye = (names, A, m, self._rows((self._eye_raw - m) @ A),
                             np.repeat(np.arange(len(P)), [len(p) for p in P]))
            self._eye_rev = self.rev
        return self._eye

    def _told(self, E, skip_same=None):
        """E (n x 192, unit rows) -> [(family voice, its lead over the next, the voices compared)] after the whitening; None - no lens."""
        eye = self.lens()
        if eye is None:
            return None
        names, A, m, X, whose = eye
        L = self._rows((E - m) @ A) @ X.T
        if skip_same:
            L[E @ self._eye_raw.T >= skip_same] = -1.0
        L = np.stack([np.sort(L[:, whose == k], 1)[:, -EYE_TOP:].mean(1) for k in range(len(names))], 1)
        o = np.argsort(-L, 1)
        return [(names[a], float(r[a] - r[b]), names) for r, a, b in zip(L, o[:, 0], o[:, 1])]

    def _signed(self, best, told, hz=None):
        """best: {voice: the best plain similarity}, told: _told() of the phrase or None. -> (the voice it is signed
        with or None, its similarity, the nearest other one's). hz: the phrase's pitch. One rule for a live phrase and
        for a rescan."""
        name = max(best, key=best.get)
        sim = best[name]
        if not self.fits(name, hz):
            return None, sim, max((s for k, s in best.items() if k != name), default=-1.0)
        ok, second = self._leads(name, sim, best, ID_MARGIN if sim >= THRESHOLD else LOW_MARGIN)
        if ok and sim >= LOW_THRESHOLD:
            return name, sim, second
        # the second look only confirms the nearest voice, it never names another one; a voice the lens does not know
        # (few prints, a stranger's profile) is still compared plainly
        if told and told[0] == name and name in EYE_FOR and told[1] >= EYE_LEAD and sim >= EYE_GATE and all(
                sim - s >= (ID_MARGIN if self.family(k) else STRANGER_LEAD)
                for k, s in best.items() if k not in told[2]):
            return name, sim, second
        return None, sim, second

    def _may_number(self, emb, dur, single):
        """May this phrase start a new «Неизвестный N»? single: () -> is it one speaker (asked last, it costs a
        fraction of a second); None - nobody can tell, so no."""
        if dur < NEW_SEC or single is None:
            return False
        like = self._best(emb, ((k, v) for k, v in self._voices().items() if self.family(k)), raw=True)[1]
        return like < NEW_LIKE and bool(single())

    def identify(self, emb, dur, learn=True, skip_same=None, single=None, hz=None, audio=None):
        """(label, similarity, known). label: profile name, or a guest cluster.
        learn=False: only look (a replay, a test) - no learning, no guest
        clusters, no enrollment sample. skip_same: prints this like the phrase
        are the phrase itself (it was learnt from) and do not count (a rescan).
        single: see _may_number - without it no new guest number is given.
        hz: the phrase's pitch (pitch.py), audio: its clip, kept with a learnt print."""
        emb = _unit(emb)
        with self.lock:
            voices = self._voices()
            if skip_same:
                voices = {k: [p for p in v if float(np.dot(emb, p)) < skip_same] for k, v in voices.items()}
            name, sim = self._best(emb, voices.items())
            learning = self.enroll["name"] if learn and time.time() < self.enroll["until"] else None
            if learning:
                # a known voice of somebody else cutting in is not a sample of this
                # one: it is closer to that voice than to the introduction phrase
                first = self.enroll["embs"][0] if self.enroll["embs"] else None
                own = float(emb @ np.asarray(first, dtype=np.float32)) if first is not None else 0.0
                if not (name is not None and sim >= THRESHOLD and not self.same_person(name, learning)
                        and sim - own >= ENROLL_LEAD):
                    self.enroll["embs"].append(emb.tolist())
            if self._strange(emb[None])[0]:
                log(f"an ignored voice ({name} {sim:.2f})")
                return "unknown", round(sim, 3), False
            if name is not None and dur < SHORT_SEC and not (sim >= SHORT_MIN and sim - self._best(
                    emb, ((k, v) for k, v in voices.items() if k != name))[1] >= LOW_MARGIN):
                # one short word says little about who: «хорошо» (1.2 s) was taken
                # for somebody who had left the house (2026-11-20)
                return "unknown", round(sim, 3), False
            if name is not None and sim >= LOW_THRESHOLD:
                best = {k: self._best(emb, [(k, v)])[1] for k, v in voices.items() if v}
                told = self._told(emb[None], skip_same)
                who, wsim, second = self._signed(best, told and told[0], hz)
                note = (f"; whitened: {told[0][0]} +{told[0][1]:.2f}" if told else "") + (f"; {hz:.0f} Hz" if hz else "")
                if who:
                    if wsim - second < ID_MARGIN:
                        log(f"{who} {wsim:.2f} vs next {second:.2f}{note} - signed")
                    if learn:
                        self._learn(who, emb, wsim, second, dur, audio)
                    return who, round(wsim, 3), self.family(who)
                if sim >= THRESHOLD:
                    log(f"{name} {sim:.2f}{note} - not sure, not recognised")
                    return "unknown", round(sim, 3), False
            if dur < CLUSTER_MIN_SEC or not learn:
                return "unknown", round(sim, 3), False
            if time.time() - self.pruned > 6 * 3600:
                self.prune()
            g, gsim = self._best(emb, ((k, v["embs"]) for k, v in self.clusters.items()))
            if g is not None and gsim >= CLUSTER_MATCH:
                cl = self.clusters[g]
                cl["count"] = cl.get("count", 0) + 1
                cl["last"] = time.time()
                if len(cl["embs"]) < CLUSTER_MAX_EMB and gsim < 0.85:
                    cl["embs"].append(emb.tolist())
                self._save_guest(g)
                return g, round(gsim, 3), False
            if not self._may_number(emb, dur, single):
                return "unknown", round(sim, 3), False
            # numbers are not reused: two different voices were both "гость-72" in one log
            n = max((int(k.split("-")[1]) for k in self.clusters if k.split("-")[-1].isdigit()), default=0) + 1
            n = max(n, self.next_guest)
            self.next_guest = n + 1
            g = f"гость-{n}"
            self.clusters[g] = {"embs": [emb.tolist()], "count": 1, "first": time.time(), "last": time.time()}
            self._save_guest(g)
            return g, 0.0, False

    # --- many prints at once (a rescan): numpy, no Python loop over prints ---
    def store_print(self, audio, emb, dur):
        """A phrase's voice print, kept (voice_clip_prints): computed once, read by every rescan."""
        self._exec("INSERT INTO voice_clip_prints (audio, dur, emb) VALUES (%s,%s,%s) ON CONFLICT (audio)"
                   " DO UPDATE SET dur = EXCLUDED.dur, emb = EXCLUDED.emb",
                   (audio, float(dur or 0), [float(x) for x in emb]))

    @staticmethod
    def _rows(embs):
        E = np.asarray(embs, dtype=np.float32).reshape(len(embs), -1)
        return E / (np.linalg.norm(E, axis=1, keepdims=True) + 1e-9)

    def _best_per(self, E, groups, skip_same=None, chunk=4000):
        """E (n x 192), groups {label: [prints]} -> (labels, B: n x labels, the best similarity in each)."""
        names, P, lab = [], [], []
        for k, v in groups.items():
            if v:
                names.append(k)
                P.extend(v)
                lab.extend([len(names) - 1] * len(v))
        if not names:
            return names, np.full((len(E), 0), -1.0, np.float32)
        P, lab = np.asarray(P, dtype=np.float32), np.asarray(lab)
        B = np.full((len(E), len(names)), -1.0, np.float32)
        for i in range(0, len(E), chunk):
            Sm = E[i:i + chunk] @ P.T
            if skip_same:
                Sm[Sm >= skip_same] = -1.0
            for k in range(len(names)):
                B[i:i + chunk, k] = Sm[:, lab == k].max(1) - self._less(names[k])
        return names, B

    def identify_many(self, embs, durs, skip_same=None, clips=None):
        """identify(learn=False) for many prints: [(label, sim, known)], the same rules. clips: their sounds - the
        pitch is read for the signed ones only (it can but take a name away, and a clip costs ~10 ms)."""
        if not len(embs):
            return []
        E = self._rows(embs)
        with self.lock:
            voices = self._voices()
            told = self._told(E, skip_same)
            strange = self._strange(E)
        names, B = self._best_per(E, voices, skip_same)
        out = []
        for i in range(len(E)):
            if not names:
                out.append(("unknown", 0.0, False))
                continue
            order = np.argsort(-B[i])
            name, sim = names[order[0]], float(B[i, order[0]])
            second = float(B[i, order[1]]) if len(names) > 1 else -1.0
            if strange[i]:
                out.append(("unknown", round(sim, 3), False))
                continue
            if (durs[i] or 0) < SHORT_SEC and not (sim >= SHORT_MIN and sim - second >= LOW_MARGIN):
                out.append(("unknown", round(sim, 3), False))
                continue
            who, wsim, _ = self._signed({k: float(B[i, j]) for j, k in enumerate(names)}, told and told[i])
            out.append((who, round(wsim, 3), self.family(who)) if who and sim >= LOW_THRESHOLD
                       else ("unknown", round(sim, 3), False))
            if clips and self.pitch_of and out[-1][0] in self.lowest and not self.fits(out[-1][0], self.pitch_of(clips[i])):
                out[-1] = ("unknown", out[-1][1], False)
        return out

    def guests_of(self, embs):
        """guest_of() for many prints: [(group or None, sim)]."""
        if not len(embs):
            return []
        with self.lock:
            groups = {k: v["embs"] for k, v in self.clusters.items()}
        names, B = self._best_per(self._rows(embs), groups)
        if not names:
            return [(None, 0.0)] * len(embs)
        k = B.argmax(1)
        return [(names[j], round(float(B[i, j]), 3)) if B[i, j] >= CLUSTER_MATCH else (None, round(float(B[i, j]), 3))
                for i, j in enumerate(k)]

    def self_sims(self, embs):
        """Likeness to her own voice for many prints (her echo)."""
        if not len(embs) or not self.self_:
            return [0.0] * len(embs)
        return list((self._rows(embs) @ np.asarray(self.self_, dtype=np.float32).T).max(1))

    def guest_of(self, emb):
        """The guest group a voice belongs to (no new group made): label or None."""
        e = _unit(emb)
        with self.lock:
            g, gsim = self._best(e, ((k, v["embs"]) for k, v in self.clusters.items()))
        return (g, round(gsim, 3)) if g is not None and gsim >= CLUSTER_MATCH else (None, round(gsim, 3))

    def claim(self, emb, name, lead=ID_MARGIN):
        """Is a voice saying «я <name>» likely that person? Its own profile must
        lead the others by `lead`: clearly for an unrecognised voice in other
        acoustics; a negative lead - "not clearly somebody else" - for close
        voices like sisters, which pass for each other."""
        e = _unit(emb)
        with self.lock:
            own = [p for p in self.profiles if self.same_person(p, name)]
            if not own:
                return None, 0.0
            mine = self._best(e, ((k, v) for k, v in self.profiles.items() if k in own))
            other = self._best(e, ((k, v) for k, v in self.profiles.items() if k not in own and k not in self._ghosts()))[1]
        ok = mine[1] >= CLAIM_MIN and mine[1] - other >= lead
        return (mine[0] if ok else None), round(mine[1], 3)

    # --- «Ева, запомни мой голос, я Маша» ---
    def start_enroll(self, name, first=None, seconds=ENROLL_SECONDS):
        with self.lock:
            self.enroll = {"name": name, "embs": [_unit(first).tolist()] if first else [],
                           "until": time.time() + seconds}

    def enrolling(self):
        with self.lock:
            on = time.time() < self.enroll["until"]
            return {"name": self.enroll["name"] if on else None, "samples": len(self.enroll["embs"]) if on else 0}

    def finish_enroll(self):
        """Profile += the collected samples; guest clusters of the same voice
        merge into it. -> (name, samples, merged clusters)"""
        with self.lock:
            name, embs = self.enroll["name"], self.enroll["embs"]
            self.enroll = {"name": None, "embs": [], "until": 0.0}
            if not name or not embs:
                return name, 0, []
            return self._enroll(name, embs, source="enroll")

    def _enroll(self, name, embs, source, trusted=False, meta=None):
        """name's voice += samples (all of them when trusted, else those like the
        first, the introduction phrase); guest clusters of that voice merge in.
        Strict, because others talk during an enrollment: a cluster merges only
        as a whole voice (its average like the samples), and only its clean
        samples. Called with the lock held."""
        if not trusted:
            first = np.asarray(embs[0], dtype=np.float32)

            def own(e):
                return float(first @ np.asarray(e, dtype=np.float32))
            embs = [embs[0]] + [e for e in embs[1:] if own(e) >= ENROLL_MATCH
                                and own(e) - self._near_other(e, name) >= ENROLL_LEAD]
        have = self.profiles.setdefault(name, [])
        new = []
        for k, e in enumerate(embs):
            if not any(float(np.dot(e, p)) > 0.99 for p in have + new):
                new.append(e)
                m = (meta or [{}] * len(embs))[k] if meta else {}
                self._add_print(name, e, source, m.get("audio"), m.get("utterance_id"))
        have.extend(new)
        self.rev += 1
        mine = [np.asarray(e, dtype=np.float32) for e in embs]
        moved = []
        for g in list(self.clusters):
            ce = self.clusters[g]["embs"]
            avg = np.mean([max(float(m @ np.asarray(c, dtype=np.float32)) for m in mine) for c in ce])
            if avg < ENROLL_MATCH:
                continue
            take = [c for c in ce if max(float(m @ np.asarray(c, dtype=np.float32)) for m in mine)
                    - self._near_other(c, name) >= ENROLL_LEAD]
            if trusted and not take:
                continue            # a voice near hers, not hers: the cluster stays a guest
            # a guest group's prints never go into a family voice: nobody listened to them, and 4 of the 30 that had
            # were nearer to another one of the family (the user, 2026-12-30) - the group only goes
            if not self.family(name):
                for c in take:
                    self._add_print(name, c, "cluster")
                have.extend(take)
                self.rev += 1
            moved.append(g)
            del self.clusters[g]
        self._drop_guests(moved)
        return name, len(new), moved

    # --- a speaker corrected on the admin page is a sample of that voice ---
    def add_corrected(self, name, emb, heard=None, audio=None, utterance_id=None, dur=0.0):
        """A phrase taken for `heard` that is `name`'s, says a person: into
        `name`'s voice the way an enrollment does, trusted; the copies auto-
        learning made of it under the wrong voice go. A 3-year-old will not do
        «запомни мой голос»: her voice is learnt from the phrases marked as hers.
        -> (profile, samples, merged clusters), or None for a guest."""
        e = _unit(emb).round(6).tolist()
        if name.strip() == "-":                                # not who she said: a voice to ignore
            self.ignore(e, audio, utterance_id, dur)
            name = None
        with self.lock:
            prof = self._profile_for(name) if name else None
            if heard:
                wrong = next((p for p in self.profiles if self.same_person(p, heard)), heard)
                if wrong != prof and self.auto.get(wrong):
                    gone = [(i, a) for i, a in self.auto[wrong] if float(np.dot(e, a)) >= 0.9]
                    if gone:
                        self.auto[wrong] = [x for x in self.auto[wrong] if x not in gone]
                        self.rev += 1
                        self._exec("DELETE FROM voice_prints WHERE id = ANY(%s)", ([i for i, _ in gone if i],))
            if not prof:
                return None                   # a guest without a name to learn: only the wrong copies went
            out = self._enroll(prof, [e], "correction", trusted=True,
                               meta=[{"audio": audio, "utterance_id": utterance_id}])
        if audio:                             # marked as somebody else before: that print goes (superseded)
            try:
                self.load()
            except Exception as ex:
                log("not reloaded after a correction:", ex)
        return out

    # --- for the ear (its split check, till it moves here too) ---
    def export(self):
        with self.lock:
            return {"profiles": {k: list(v) for k, v in self.profiles.items() if self.family(k)},
                    "self": list(self.self_)}

    def names(self):
        """The family's voices (strangers' profiles are not names to call)."""
        with self.lock:
            return sorted(k for k in self.profiles if self.family(k))
