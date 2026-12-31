"""The photo search with fewer filters when nothing fits (app/skills/photos _find), photolib stubbed.
    python tools/test_photo_find.py"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import photolib  # noqa: E402
from skills import photos  # noqa: E402

AREA = {"min_lat": 1, "max_lat": 2, "min_lon": 1, "max_lon": 2}
FULL = {"query": "q", "said": "s", "person_ids": [1], "person_mode": "or", "area": AREA, "place": "X", "place_albums": [5]}


def key(f):
    return "".join(c for c, k in (("q", "query"), ("p", "person_ids"), ("a", "area")) if f.get(k))


def run(f, answers):
    """answers: {the filters present, e.g. "qpa": [(id, confidence)]} -> (ids, note, the searches made)"""
    asked = []

    def search_by(g, want=66):
        asked.append(key(g))
        found = [{"image_id": i, "confidence": c} for i, c in answers.get(key(g), [])]
        return found, len(found)
    photolib.search_by = search_by
    got, total, used = photos._find(f)
    assert total == len(got)
    return [p["image_id"] for p in got], used.get("note", ""), asked, used


def without(*keys):
    return {k: v for k, v in FULL.items() if k not in keys}


# found: one search, no word about it
assert run(FULL, {"qpa": [(1, .8)]})[:3] == ([1], "", ["qpa"])
# nothing by the face -> without it; the filters used have no person any more
ids, note, asked, used = run(FULL, {"qa": [(2, .7), (3, .3)]})
assert (ids, asked) == ([2, 3], ["qpa", "qa"]) and note.startswith("По лицу") and "person_ids" not in used and used["area"]
# only weak ones there -> without the place too
ids, note, asked, used = run(FULL, {"qa": [(2, .3)], "q": [(4, .9)]})
assert (ids, asked) == ([4], ["qpa", "qa", "q"]) and note.startswith("Ни по лицу") and "place" not in used
# nothing like it anywhere -> the person's photos of that place
ids, note, asked, _ = run(FULL, {"q": [(4, .4)], "pa": [(5, None)]})
assert (ids, asked) == ([5], ["qpa", "qa", "q", "pa"]) and note.startswith("Именно")
# weak photos of the person: the strong ones by the description first, the weak ones stay, no doubles
ids, note, asked, used = run(FULL, {"qpa": [(1, .1), (2, .1)], "qa": [(2, .97), (3, .9), (9, .2)]})
assert (ids, asked) == ([2, 3, 1], ["qpa", "qa"]) and note.startswith("Сначала") and used["person_ids"]
ids, note, _, _ = run(FULL, {"qpa": [(1, .1)], "qa": [(i, .9) for i in range(10, 30)]})
assert len(ids) == photos.EXTRA + 1 and ids[-1] == 1
# the days are named: the person's own photos of them follow the similar ones, no doubles
DAYS = dict(FULL, date_from="2012-11-10", date_to="2012-11-16")
ids, note, asked, used = run(DAYS, {"qa": [(2, .9), (3, .3), (6, .8)], "pa": [(5, None), (6, None)]})
assert (ids, asked) == ([2, 5, 6], ["qpa", "qa", "pa"]) and note.startswith("Сначала похожие,") and used["person_ids"]
ids, note, _, used = run(DAYS, {"qa": [(2, .9)]})
assert ids == [2] and note.startswith("По лицу") and "person_ids" not in used
# weak ones and nothing better: as they are, silently
assert run(FULL, {"qpa": [(1, .1)], "qa": [(2, .4)], "q": [(3, .99)]})[:3] == ([1], "", ["qpa", "qa"])
# nonsense stays "nothing found"; a person alone is not shown instead of what was asked
assert run(without("person_ids", "person_mode"), {"q": [(4, .4)], "a": [(5, None)]})[:3] == ([], "", ["qa", "q"])
assert run({"query": "q", "person_ids": [1]}, {"p": [(5, None)]})[:3] == ([], "", ["qp", "q"])
# weak but nobody was named, or no description: as before, one search
assert run(without("person_ids"), {"qa": [(1, .1)], "q": [(2, .9)]})[:3] == ([1], "", ["qa"])
assert run(without("query"), {})[:3] == ([], "", ["pa"])
print("ok")
