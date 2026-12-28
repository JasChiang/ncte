"""One thing, one name over the whole book (ADR-131), asked once after translating.

Scenes are translated side by side, each choosing for itself how to say a word that is not in the term list: a helmet
is 「頭盔」 in one scene and 「安全帽」 in the next. A publisher's editor makes the names agree at the end, with the whole
book in hand; this step does. The program lists the recurring words of the source (katakana, kanji) whose paragraphs do
not all have the same Chinese in them, with the places: a count of strings, which also lists every word that Chinese
simply says in different ways. The model says which of them are one concrete thing under different names, which name the
book keeps, and which places are to change: a word may be two things (a net to catch balls, the net on the table), so
the places are judged one by one (ADR-059). Those paragraphs go back to the translator through the usual fix and its
check. The name goes to the term list when every place shown is that one thing, for the volumes to come.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from typing import Any

from ..epub.units import PH_RE, match_text
from ..llm.schemas import ConsistencyOutput
from ..memory import repository as repo
from ..memory.db import Transaction
from ..series import SERIES_SCOPE
from ..translation.cache import latest_texts
from .terms import sentence

MIN_COUNT = 3  # paragraphs with the word
MAX_WORDS = 900  # the most frequent, per pass
PER_REQUEST = 30  # words per request
SHOWN_SAME, SHOWN_OTHER = 2, 6  # places shown per word: with the usual Chinese, without it
MAX_TERMS = 60  # entries of the term list given with a request
SHOWN_CHARS = 90  # of the translation, around where the word should be
ISSUE = "consistency"
NOTE = "全書統一"
_WORD = re.compile("[ァ-ヺー]{2,}|[㐀-䶿一-鿿々]{2,6}")
_HAN = re.compile("[㐀-䶿一-鿿A-Za-z]+")
# what the translator is asked with each place sent back (kept out of what the fix check reads as the suggestion)
FIX_NOTE = ("同一個東西全書要用同一個名稱。請對照原文，只改這個詞的譯法（以及因此要調整的量詞、語序），其他照舊；"
            "這一段的這個詞如果指的是別的東西，就維持原譯。")


def _grams(text: str) -> set[str]:
    return {text[i:i + n] for n in (2, 3, 4, 5) for i in range(len(text) - n + 1) if _HAN.fullmatch(text[i:i + n])}


def _usual(at: list[int], grams: list[set[str]], spread: Counter[str], total: int) -> str | None:
    """The Chinese most of these paragraphs have in common and the rest of the book does not: the likely rendering.
    When nearly all share it, the longer form only some of them have (太空 in all, 太空衣 in most); None when there is
    no telling, or nothing to tell apart."""
    n = len(at)
    counts = Counter(g for i in at for g in grams[i])
    # much more often here than in the paragraphs without the word
    own = {g: k for g, k in counts.items() if k >= 2 and k / n > 15 * (spread[g] - k) / max(1, total - n)}
    if not own:
        return None
    best = max(own, key=lambda g: (own[g], len(g), g))
    if own[best] / n < 0.85:
        return best
    longer = [g for g in own if best in g and len(g) == len(best) + 1 and 0.3 <= own[g] / n <= 0.9]
    return max(longer, key=lambda g: (own[g], g)) if longer else None


def _names(conn: sqlite3.Connection, book_id: str) -> set[str]:
    """Names of people, every form of a card: naming decides them (and how each speaker says them)."""
    out = {r[0] for r in conn.execute(f"SELECT source_term FROM glossary WHERE {SERIES_SCOPE} AND category='character'",
                                      (book_id,))}
    for c in repo.characters(conn, book_id):
        out |= {c["canonical_name"], *json.loads(c["aliases_json"] or "[]")}
    return out


def collect(conn: sqlite3.Connection, book_id: str, story: set[str] | None = None) -> list[dict[str, Any]]:
    """The words whose Chinese is not one string over at least two scenes, most frequent first: ``ja``, ``listed`` (the
    term list's rendering), ``fixed`` (a person's or an official edition's: the name to keep), ``count``, ``same`` and
    ``other`` (the places with and without the usual Chinese), each place with its unit id, translation id, texts."""
    best = latest_texts(conn, book_id)
    skip = _names(conn, book_id)
    listed = {r["source_term"]: r for r in conn.execute(f"SELECT * FROM glossary WHERE {SERIES_SCOPE}", (book_id,))}
    paras: list[dict[str, Any]] = []
    found: dict[str, list[int]] = {}
    for r in conn.execute("SELECT * FROM units WHERE book_id=? AND translatable=1 AND kind='text' AND spine_index IS "
                          "NOT NULL ORDER BY ordinal", (book_id,)):
        t = best.get(r["id"])
        if t is None or not t["text"].strip() or (story is not None and r["resource_href"] not in story):
            continue
        ja = match_text(r["plain_text"])
        for w in dict.fromkeys(_WORD.findall(ja)):
            if w not in skip:
                found.setdefault(w, []).append(len(paras))
        paras.append({"unit_id": r["id"], "tid": t["id"], "scene": r["scene_id"], "ja": ja,
                      "zh": PH_RE.sub("", t["text"]), "human": t["status"] == "human"})
    grams = [_grams(p["zh"]) for p in paras]
    spread = Counter(g for s in grams for g in s)
    out: list[dict[str, Any]] = []
    for w, at in found.items():
        if len(at) < MIN_COUNT or len({paras[i]["scene"] for i in at}) < 2:
            continue
        g = listed.get(w)
        zh = g["target_term"] if g is not None and g["target_term"] else _usual(at, grams, spread, len(paras))
        other = [paras[i] for i in at if zh not in paras[i]["zh"]] if zh else []
        if not other:
            continue
        out.append({"ja": w, "count": len(at), "same": [paras[i] for i in at if zh in paras[i]["zh"]], "other": other,
                    "listed": g["target_term"] if g is not None else None,
                    "fixed": g is not None and bool(g["verified"] or g["origin"] in ("user", "official"))})
    return _together(sorted(out, key=lambda x: (-int(x["count"]), str(x["ja"])))[:MAX_WORDS])


def _together(words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A word and the words it is part of (高位, 高位悪魔) one after the other, so one request decides them alike."""
    out: list[dict[str, Any]] = []
    left = list(words)
    while left:
        group, more = [left.pop(0)], True
        while more:
            kin = [w for w in left if any(w["ja"] in g["ja"] or g["ja"] in w["ja"] for g in group)]
            left = [w for w in left if w not in kin]
            group += kin
            more = bool(kin)
        out += group
    return out


def _related(conn: sqlite3.Connection, book_id: str, words: list[dict[str, Any]]) -> list[dict[str, str]]:
    """The term list's entries that share a piece of the source with these words: what is already named."""
    def pieces(t: str) -> set[str]:
        return {t[i:i + 2] for i in range(len(t) - 1)}

    mine = set().union(*(pieces(w["ja"]) for w in words)) if words else set()
    asked = {w["ja"] for w in words}
    rows = conn.execute(f"SELECT source_term, target_term FROM glossary WHERE {SERIES_SCOPE} AND category!='character' "
                        "ORDER BY id", (book_id,)).fetchall()
    return [{"ja": r[0], "zh": r[1]} for r in rows if r[1] and r[0] not in asked and pieces(r[0]) & mine][:MAX_TERMS]


def _spread(items: list[Any], n: int) -> list[Any]:
    return items if len(items) <= n else [items[round(i * (len(items) - 1) / (n - 1))] for i in range(n)]


def _around(p: dict[str, Any], ja: str) -> str:
    """The translation, cut around where the word should be when long (its place in the source, in proportion)."""
    zh = p["zh"]
    if len(zh) <= SHOWN_CHARS:
        return str(zh)
    mid = int(p["ja"].find(ja) / max(1, len(p["ja"])) * len(zh))
    start = max(0, min(mid - SHOWN_CHARS // 2, len(zh) - SHOWN_CHARS))
    return str(zh[start:start + SHOWN_CHARS])


def requests(conn: sqlite3.Connection, book_id: str,
             words: list[dict[str, Any]]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """(payload, lookup) per PER_REQUEST words. Codes are unique over the whole step: ``w`` a word, ``p`` a place."""
    out = []
    n = 0
    for i in range(0, len(words), PER_REQUEST):
        items, refs, places = [], {}, {}
        terms = _related(conn, book_id, words[i:i + PER_REQUEST])
        for k, w in enumerate(words[i:i + PER_REQUEST], i + 1):
            refs[f"w{k}"] = w
            shown = []
            for p in [*_spread(w["same"], SHOWN_SAME), *_spread(w["other"], SHOWN_OTHER)]:
                n += 1
                places[f"p{n}"] = (w["ja"], p)
                shown.append({"ref": f"p{n}", "ja": sentence(p["ja"], w["ja"]), "zh": _around(p, w["ja"])})
            items.append({"ref": f"w{k}", "ja": w["ja"], "count": w["count"],
                          **({"listed": w["listed"]} if w["listed"] else {}),
                          **({"fixed": True} if w["fixed"] else {}), "places": shown})
        out.append(({"task": "consistency", "words": items, **({"glossary": terms} if terms else {})}, {"_words": refs, "_places": places}))
    return out


def apply(conn: sqlite3.Connection, book_id: str, results: list[tuple[ConsistencyOutput, dict[str, Any]]]
          ) -> tuple[dict[str, int], list[dict[str, Any]]]:
    """What the model found, kept as far as the text bears it out: a place to change has one of the other names in it.
    A place that was not shown goes with those shown when the name in it was to change at every place shown. Returned:
    each word with ``use``, ``reason`` and ``hits`` (the places to send back)."""
    stats = {"words_named": 0, "rejected": 0, "glossary": 0}
    out: list[dict[str, Any]] = []
    with Transaction(conn):
        for parsed, lk in results:
            for a in parsed.words:
                w, use = lk["_words"].get(a.ref.strip()), a.use.strip()
                if w is not None and w["fixed"]:
                    use = w["listed"]
                names = sorted({v.strip() for v in a.variants} - {"", use}, key=len, reverse=True)
                if w is None or not use or not names:
                    stats["rejected"] += 1
                    continue
                shown = {r: p for r, (ja, p) in lk["_places"].items() if ja == w["ja"]}

                def other(p: dict[str, Any], use: str = use, names: list[str] = names) -> str | None:
                    rest = p["zh"].replace(use, "") if not any(use in n for n in names) else p["zh"]
                    return next((n for n in names if n in rest), None)

                change = {r.strip() for r in a.change} & set(shown)
                hits = [p for r, p in shown.items() if r in change and other(p)]
                left = {other(p) for r, p in shown.items() if r not in change} - {None}
                seen = {p["unit_id"] for p in shown.values()}
                hits += [p for p in [*w["same"], *w["other"]]
                         if p["unit_id"] not in seen and (v := other(p)) and v not in left]
                hits = [{**p, "variant": other(p)} for p in hits if not p["human"]]
                if not hits:
                    stats["rejected"] += 1
                    continue
                stats["words_named"] += 1
                if not w["fixed"] and all(r in change or use in p["zh"] for r, p in shown.items()) and \
                        repo.note_rendering(conn, book_id, w["ja"], use, f"{NOTE}：{a.reason.strip()}"[:300],
                                            first_unit_id=min([*w["same"], *w["other"]], key=lambda p: p["tid"])["unit_id"]):
                    stats["glossary"] += 1
                out.append({"ja": w["ja"], "use": use, "reason": a.reason.strip(), "hits": hits})
    return stats, out
