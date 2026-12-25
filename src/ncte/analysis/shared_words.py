"""Different words of the book rendered with the same Chinese word (ADR-127).

Naming looks at each name by itself, and the book's terms (two peoples, a kind of magic) keep the rendering the
reading gave them, so 精霊 and エルフ can both become 「精靈」 and the reader takes one for the other. After naming,
the program lists the renderings that share a Chinese word (or are the same) although their source words share
nothing, with example sentences; the model says which are different things that a reader would mix up, and renders
those differently. The program compares strings and never judges whether two words mean the same (ADR-059).
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from ..epub.units import match_text, shown_excerpt
from ..llm.schemas import NamingItem, NamingOutput
from ..series import SERIES_SCOPE

CATEGORIES = ("term", "skill", "item", "organization", "place")  # people are told apart by their cards
PER_SIDE = 4  # terms shown for each source word of a group, the most used
MAX_GROUPS = 20
MIN_WORD = 2
_KATAKANA = re.compile(r"[ァ-ヺー]{2,}")
_CHINESE = re.compile(r"[々〇\u3400-\u9fff\uf900-\ufaff]+")


def _pieces(text: str) -> set[str]:
    return {text[i:i + MIN_WORD] for i in range(len(text) - MIN_WORD + 1)}


def _chinese_pieces(zh: str) -> set[str]:
    """The Chinese words two renderings may share: letters (Crystal, Mister) and punctuation (「小鎮／港都」) are none."""
    return {p for p in _pieces(zh) if _CHINESE.fullmatch(p)}


def _alone(word: str, text: str) -> bool:
    """``word`` (katakana) as a word of its own, not inside a longer katakana word."""
    return re.search(rf"(?<![ァ-ヺー]){re.escape(word)}(?![ァ-ヺー])", text) is not None


def _apart(a: dict[str, Any], b: dict[str, Any], word: str) -> bool:
    """Whether the source gives ``a`` and ``b`` no word in common for the Chinese ``word`` they share: nothing in
    common at all, or the same rendering for two source forms neither of which contains the other."""
    if a["_entity"] == b["_entity"] or a["ja"] in b["ja"] or b["ja"] in a["ja"]:
        return False
    return a["zh"] == b["zh"] == word or not _pieces(a["ja"]) & _pieces(b["ja"])


def _sides(terms: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """The group's terms by source word: those that share a piece of the source are one side."""
    sides: list[list[dict[str, Any]]] = []
    for t in terms:
        mine = [s for s in sides if any(_pieces(t["ja"]) & _pieces(x["ja"]) for x in s)]
        for s in mine:
            sides.remove(s)
        sides.append([t, *(x for s in mine for x in s)])
    return sides


def collect(conn: sqlite3.Connection, book_id: str) -> list[dict[str, Any]]:
    """The groups to ask about: ``word`` (the shared Chinese), ``terms`` (each source form with its rendering, count
    and sentences). A katakana word inside a listed term that the book also uses by itself, not in the term list, comes
    with it (``zh`` null): the terms built on it and the word itself are to be rendered alike."""
    from .naming import _book_texts, term_pattern

    texts = _book_texts(conn, book_id)
    known, terms = set(), []
    for g in conn.execute(f"SELECT * FROM glossary WHERE {SERIES_SCOPE} ORDER BY id", (book_id,)):
        known.add(g["source_term"])
        zh = g["target_term"] or ""
        if g["category"] not in CATEGORIES or len(zh) < MIN_WORD:
            continue
        hits = [raw for _, t, raw in texts if term_pattern(g["source_term"]).search(t)]
        if hits:
            terms.append({"ja": g["source_term"], "zh": zh, "category": g["category"], "count": len(hits),
                          "samples": [shown_excerpt(t, g["source_term"], 36) for t in hits[:2]],
                          # a person's, an official edition's, or an earlier volume's: readers know it already
                          **({"fixed": True} if g["verified"] or g["origin"] in ("user", "official")
                             or g["book_id"] != book_id else {}),
                          "_entity": g["entity_id"] or g["source_term"]})
    by_word: dict[str, list[dict[str, Any]]] = {}
    for t in terms:
        for w in {*_chinese_pieces(t["zh"]), t["zh"]}:
            by_word.setdefault(w, []).append(t)
    groups: list[tuple[str, list[dict[str, Any]]]] = []
    for word, ts in by_word.items():
        if any(_apart(a, b, word) for i, a in enumerate(ts) for b in ts[i + 1:]):
            groups.append((word, ts))
    # the longest word for the same terms, and no group whose terms are all in another
    groups.sort(key=lambda g: (-len(g[1]), -len(g[0]), g[0]))
    kept: list[tuple[str, list[dict[str, Any]]]] = []
    for word, ts in groups:
        if not any({x["ja"] for x in ts} <= {x["ja"] for x in other} for _, other in kept):
            kept.append((word, ts))
    out = []
    for word, ts in kept[:MAX_GROUPS]:
        shown = [t for side in _sides(ts) for t in sorted(side, key=lambda x: -x["count"])[:PER_SIDE]]
        for w in dict.fromkeys(w for t in shown for w in _KATAKANA.findall(t["ja"])):
            if w not in known and (hits := [raw for _, t, raw in texts if _alone(w, t)]) and not any(w == t["ja"] for t in shown):
                shown.append({"ja": w, "zh": None, "category": "term", "count": len(hits),
                              "samples": [shown_excerpt(t, w, 36) for t in hits[:2]]})
        out.append({"word": word, "terms": shown})
    return out


def request(conn: sqlite3.Connection, book_id: str, *, definitions: bool = True) -> dict[str, Any] | None:
    """The request, each term with a code (a term in two groups has one); None when nothing shares a word."""
    groups = collect(conn, book_id)
    if not groups:
        return None
    from ..memory.terms import definitions_shown

    last = conn.execute("SELECT MAX(ordinal) FROM units WHERE book_id=?", (book_id,)).fetchone()[0] or 0
    defs = definitions_shown(conn, book_id, last) if definitions else {}
    codes: dict[str, str] = {}
    return {"task": "shared_words", "groups": [{"word": g["word"], "terms": [
        {"ref": codes.setdefault(t["ja"], f"t{len(codes) + 1}"), **{k: v for k, v in t.items() if not k.startswith("_")},
         **({"definition": defs[t["ja"]]} if t["ja"] in defs else {})} for t in g["terms"]]} for g in groups]}


def _taiwan(text: str) -> str:
    """Japanese kanji forms as Taiwan writes them (悪魔 → 惡魔), to find a rendering among the source's own words."""
    import opencc

    return str(opencc.OpenCC("jp2t").convert(text))


def unusable(conn: sqlite3.Connection, book_id: str, payload: dict[str, Any], parsed: NamingOutput) -> list[str]:
    """The renderings given that already mean something else in this book: another term has it, or the source itself
    uses that word (「森に住む妖精、エルフ」: 妖精 is no name for エルフ here). A reading of the word that has it is
    the same thing (上級悪魔《グレーターデーモン》)."""
    from .naming import _book_texts, _clean

    asked = {t["ref"]: t for g in payload["groups"] for t in g["terms"]}
    others: dict[str, list[tuple[str, list[str]]]] = {}
    for r in conn.execute(f"SELECT source_term, target_term, readings_json FROM glossary WHERE {SERIES_SCOPE}", (book_id,)):
        others.setdefault(r[1], []).append((r[0], json.loads(r[2] or "[]")))
    whole = ""
    out = []
    for it in parsed.names:
        t, zh = asked.get(it.ref), _clean(it.zh)
        if t is None or not zh or zh == t["zh"]:
            continue
        whole = whole or _taiwan("\n".join(x for _, x, _ in _book_texts(conn, book_id)))
        same = [ja for ja, readings in others.get(zh, []) if ja == t["ja"] or t["ja"] in readings]
        if (others.get(zh) and not same) or (not same and zh in whole and zh not in _taiwan(t["ja"])):
            out.append(zh)
    return list(dict.fromkeys(out))


def apply(conn: sqlite3.Connection, book_id: str, payload: dict[str, Any], parsed: NamingOutput, *,
          run_id: str | None = None) -> dict[str, int]:
    """The renderings the model gives, as naming's (listed with the others, a person can still choose). A fixed term
    stays; a group given a rendering that means something else in the book (``unusable``) is left as it was, all of
    it: its words are rendered alike or not at all."""
    from ..memory.repository import ensure_glossary
    from .naming import _clean, apply_naming

    asked = {t["ref"]: t for g in payload["groups"] for t in g["terms"]}
    bad = set(unusable(conn, book_id, payload, parsed))
    given = {it.ref: _clean(it.zh) for it in parsed.names}
    left = {t["ref"] for g in payload["groups"] if any(given.get(t["ref"]) in bad for t in g["terms"]) for t in g["terms"]}
    items: list[NamingItem] = []
    names: list[dict[str, Any]] = []
    stats = {"changed": 0, "added": 0, "rejected": 0}
    for it in parsed.names:
        t, zh = asked.get(it.ref), _clean(it.zh)
        if t is None or not zh or t.get("fixed") or it.ref in left:
            stats["rejected"] += 1
            continue
        if zh == t["zh"] or any(n["ref"] == t["ja"] for n in names):
            continue
        if t["zh"] is None:
            first = next((r[0] for r in conn.execute("SELECT id, plain_text FROM units WHERE book_id=? ORDER BY ordinal",
                                                     (book_id,)) if _alone(t["ja"], match_text(r[1]))), None)
            ensure_glossary(conn, book_id, t["ja"], zh, category="term", origin="naming", first_unit_id=first)
        stats["added" if t["zh"] is None else "changed"] += 1
        names.append({"ref": t["ja"], "ja": t["ja"], "zh": t["zh"], "category": t["category"], "count": t["count"]})
        items.append(NamingItem(ref=t["ja"], zh=zh, reason=it.reason, alternatives=it.alternatives))
    if items:
        apply_naming(conn, book_id, {"names": names}, NamingOutput(names=items), run_id=run_id)
    return stats
