"""A house style for the book, chosen by the model after reading (ADR-053).

A Taiwan edition keeps one way of handling honorifics through the whole book (さん rendered as 先生／小姐 or left
out, 様 as 大人 …) and keeps each character's habits of speech the same (a 「〜っす」 that always sounds the same in
Chinese). Without a choice, the translation drifts scene by scene. After reading, the model looks at how people in
this book address each other, the main characters' lines and the speech endings the program counted for each, and
chooses: the honorific policy, each main character's habits with a rendering, and a few house rules for this book.
They go into the series style (``memory.style``) unless a person has set it, and reach naming and every translation.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from typing import Any

from ..epub.units import match_text, source_form
from ..llm.schemas import HouseStyleOutput
from ..memory.address import calls_by
from ..memory.repository import (
    character_basics,
    model_name,  # someone of another time: with the model's reading (ADR-103)
)
from ..memory.style import SeriesStyle, VolumeStyle, load_style, save_style
from ..series import SERIES_SCOPE, scope_ids, volume_of, volumes
from .impressions import main_characters


def _of_others(conn: sqlite3.Connection, book_id: str, style: SeriesStyle) -> tuple[list[str], dict[str, str], set[str]]:
    """The rules and ways of speaking the series has from its other volumes, in the volumes' order, and the rules they
    dropped (ADR-121). What no volume is recorded for is kept as from another, when the series has another."""
    if len(scope_ids(conn, book_id)) < 2:
        return [], {}, set()
    vols = volumes(conn)
    recorded = list(style.volumes.values())
    rules = [r for r in style.rules if not any(r in v.rules for v in recorded)]
    voices = {k: t for k, t in style.voices.items() if not any(k in v.voices for v in recorded)}
    dropped: set[str] = set()
    for b, v in sorted(style.volumes.items(), key=lambda x: (vols.get(x[0], 1.0), x[0])):
        if b != book_id:
            rules += v.rules
            voices.update(v.voices)
            dropped |= set(v.dropped)
    return [r for r in dict.fromkeys(rules) if r not in dropped], voices, dropped


LINES = 12  # spread through the book
MAX_RULES = 10  # house rules one volume sets; each main honorific type may take one (ADR-074)
MAX_SERIES_RULES = 20  # rules a series keeps, earlier volumes' included (ADR-120)
READER_NOTES = 40  # notes from reading; a book has a few (3 in one 3,300-paragraph book)
EXAMPLES = 8  # one line for each repeated ending, so a habit is seen whatever the spread picks
_END = re.compile(r"[」』！？!?…―─。、　 ～ー\s]+$")


def _ending_counts(lines: list[str]) -> list[tuple[str, int]]:
    cnt: Counter[str] = Counter()
    for q in lines:
        q = _END.sub("", match_text(q).strip("「『"))
        for n in (2, 3, 4):
            if len(q) > n + 1:
                cnt[q[-n:]] += 1
    out: list[tuple[str, int]] = []
    for e, k in cnt.most_common(30):
        if k >= 4 and not any(e in o or o in e for o, _ in out):
            out.append((e, k))
    return out[:6]


def endings(lines: list[str]) -> list[str]:
    """Line endings this character repeats (2–4 characters, at least 4 times): candidates for a habit of speech; the
    model decides which are habits."""
    return [f"〜{e}（{k} 次）" for e, k in _ending_counts(lines)]


def _pick(said: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Lines spread through the book, then one line for each repeated ending not among them, in book order."""
    idx = set(range(len(said))) if len(said) <= LINES else {j * (len(said) - 1) // (LINES - 1) for j in range(LINES)}
    for e, _ in _ending_counts([q for q, _ in said])[:EXAMPLES]:
        shown = [i for i in idx if _END.sub("", match_text(said[i][0])).endswith(e)]
        if not shown and (hit := next((i for i, (q, _) in enumerate(said)
                                       if _END.sub("", match_text(q).strip("「『")).endswith(e)), None)) is not None:
            idx.add(hit)
    return [said[i] for i in sorted(idx)]


def well_placed(conn: sqlite3.Connection, utterance_id: str, character_id: str) -> bool:
    """The reading put this line to this character on strong evidence (a tag, the action beside it, an answer to
    the name, knowledge only they have, a quote that runs on), not on how it sounds."""
    from ..llm.schemas import STRONG_EVIDENCE

    for (ev,) in conn.execute("SELECT evidence_json FROM speaker_hypotheses WHERE utterance_id=? AND "
                              "candidate_character_id=?", (utterance_id, character_id)):
        try:
            if set(json.loads(ev).get("evidence_types") or []) & STRONG_EVIDENCE:
                return True
        except (ValueError, AttributeError):
            continue
    return False


def request(conn: sqlite3.Connection, book_id: str) -> tuple[dict[str, Any], dict[str, str]]:
    """Characters with lines spread through the book (with the current translation of each line's paragraph when there
    is one), the forms of address, and the names already chosen: a habit's rendering keeps to what the book already
    says, and names and nicknames are naming's choice, not the house style's."""
    from ..epub.units import PH_RE
    from ..translation.cache import latest_texts

    best = latest_texts(conn, book_id)
    chars, refs, items = main_characters(conn, book_id), {}, []
    for k, c in enumerate(chars, 1):
        rows = conn.execute("SELECT id, quote_text, unit_id, status FROM utterances WHERE speaker_id_nullable=? AND "
                            "book_id=? ORDER BY id", (c["id"], book_id)).fetchall()
        said = [(r[1], r[2]) for r in rows]
        # read as his on weak grounds only (the way he talks, a pronoun): never a habit alone — the habit would be
        # proved by itself. A line he is placed in by what the text shows (the action beside it, answering to his
        # name) counts: in a light novel few lines carry a tag (2 of 49 in one prologue), and none would count.
        guessed = {(r[1], r[2]) for r in rows if r[3] == "inferred" and not well_placed(conn, r[0], c["id"])}
        lines: list[dict[str, Any]] = []
        for q, uid in _pick(said):
            line: dict[str, Any] = {"ja": match_text(q)[:80]}
            if (q, uid) in guessed:
                line["guess"] = True
            if (t := best.get(uid)) is not None:
                line["zh"] = PH_RE.sub("", t["text"]).strip()[:120]  # the paragraph as translated now
            lines.append(line)
        from ..memory.repository import impressions_of

        # the whole book's view (a style for the book): every stretch, with where it holds from
        stretches = impressions_of(conn, c["id"])
        voice = "；".join((f"〔{s['period']}〕" if s["period"] else f"〔§{s['since_ordinal']}起〕" if len(stretches) > 1 else "")
                         + s["voice"] for s in stretches)
        refs[f"c{k}"] = c["id"]
        items.append({"ref": f"c{k}", "name": model_name(c), "ja": c["canonical_name"],
                      **character_basics(conn, c["id"]), **({"voice": voice} if voice else {}), "lines": lines,
                      "repeated_endings": endings([q for q, _ in said])})
    counted: dict[str, int] = {}
    for a in conn.execute("SELECT * FROM address_terms WHERE book_id=?", (book_id,)):
        if calls_by(conn, a):  # a title talked about (『賢者』が死んだ) is not a way of calling anyone
            counted[a["form_ja"]] = counted.get(a["form_ja"], 0) + int(a["uses"] or 0)
    forms = [f"{f}×{n}" for f, n in sorted(counted.items(), key=lambda x: -x[1])[:40]]
    names = [f"{g['source_term']}→{g['target_term']}" for g in conn.execute(
        f"SELECT source_term, target_term FROM glossary WHERE {SERIES_SCOPE} ORDER BY book_id!=?, verified DESC, id LIMIT 80",
        (book_id, book_id))]
    req: dict[str, Any] = {"task": "house_style", "characters": items, "address_forms": forms}
    existing = load_style(conn, book_id)
    theirs, their_voices, _ = _of_others(conn, book_id, existing)
    if theirs or their_voices or any(b != book_id for b in existing.volumes):
        rules = [{"ref": f"r{k}", "rule": r} for k, r in enumerate(theirs, 1)]
        refs.update({r["ref"]: r["rule"] for r in rules})
        req["existing_style"] = {"honorifics": existing.honorifics, "rules": rules, "voices": their_voices}
    if names:
        req["names"] = names
    # what reading found at one paragraph (a style borrowed from a classic, a reference): a device the book uses
    # again elsewhere, even before that paragraph, can become a rule tied to how those sentences are written
    found = [{"at": r["ordinal"], "term": r["term"], "explanation": r["explanation"][:200]} for r in conn.execute(
        "SELECT u.ordinal, n.term, n.explanation FROM reader_notes n JOIN units u ON u.id=n.unit_id WHERE n.book_id=? "
        "AND n.status!='dropped' ORDER BY u.ordinal LIMIT ?", (book_id, READER_NOTES))]
    if found:
        req["reader_notes"] = found
    return req, refs


def _series_rules(old: list[str], new: list[str], dropped: set[str]) -> tuple[list[str], int]:
    """The earlier volumes' rules without the ones the model folded into a new rule, then this volume's own. The list
    is bounded; this volume's rules are always in it (they are what the book about to be translated needs), so what
    does not fit comes off the end of the earlier ones. Returns the rules and how many did not fit."""
    new = list(dict.fromkeys(new))[:MAX_RULES]
    kept = [r for r in dict.fromkeys(old) if r not in dropped or r in new]
    room = MAX_SERIES_RULES - len([r for r in new if r not in kept])
    lost = [r for r in kept[max(0, room):] if r not in new]
    kept = [r for r in kept if r not in lost]
    return [*kept, *[r for r in new if r not in kept]], len(lost)


def apply(conn: sqlite3.Connection, book_id: str, parsed: HouseStyleOutput, refs: dict[str, str]) -> dict[str, int]:
    """Into the series style when no person has set it (or the model set it before); returns what was kept."""
    lost = 0
    style = load_style(conn, book_id)
    if not (style.is_default() or style.auto):
        return {"kept_human_style": 1}
    names = {r["id"]: r["canonical_name"] for r in conn.execute("SELECT id, canonical_name FROM characters")}
    # kept with the character's way of speaking: it goes wherever that goes (translation, proofreading, later volumes)
    voices = {names[refs[p.ref]]: f"指這個角色的代名詞，全書用「{p.pronoun}」" + (f"（{p.note.strip()}）" if p.note.strip() else "")
              for p in parsed.pronouns if refs.get(p.ref) in names}
    for h in parsed.habits:
        cid = refs.get(h.ref)
        habit = source_form(h.habit_ja)  # the book's words, without a reading they were quoted with
        if cid not in names or not habit or not h.render_zh.strip():
            continue
        line = f"「{habit}」譯作「{h.render_zh.strip()}」" + (f"（{h.note.strip()}）" if h.note.strip() else "")
        voices[names[cid]] = (voices.get(names[cid], "") + "；" + line).lstrip("；")
    # this volume's part of the series style is replaced, the other volumes' stays (ADR-121): a volume read again, in
    # whatever order, neither doubles its own rules nor wipes another's
    mine = VolumeStyle(rules=list(dict.fromkeys(r.strip() for r in parsed.rules if r.strip()))[:MAX_RULES], voices=voices,
                       dropped=[refs[x] for x in parsed.drop_rules if x in refs and x.startswith("r")])
    theirs, their_voices, dropped = _of_others(conn, book_id, style)
    kept, lost = _series_rules(theirs, mine.rules, dropped | set(mine.dropped))
    vols, here = volumes(conn), volume_of(conn, book_id)
    others = {b: v for b, v in style.volumes.items() if b != book_id}
    at = {r: vols.get(b, 1.0) for b, v in {**others, book_id: mine}.items() for r in v.rules}
    later = {k for b, v in others.items() if vols.get(b, 1.0) > here for k in v.voices}
    honorifics, reason = parsed.honorifics, parsed.honorifics_reason.strip()[:300]
    if theirs or their_voices or others:  # what the other volumes are translated with
        honorifics, reason = style.honorifics, style.honorifics_reason or reason
    new = SeriesStyle(honorifics=honorifics, honorifics_reason=reason, rules=sorted(kept, key=lambda r: at.get(r, 0.0)),
                      voices={**their_voices, **{k: v for k, v in voices.items() if k not in later}}, notes=style.notes,
                      auto=True, volumes={**style.volumes, book_id: mine})
    save_style(conn, book_id, new)
    return {"habits": len(parsed.habits), "pronouns": len(parsed.pronouns), "rules": len(new.rules), **({"rules_dropped": lost} if lost else {})}


def names_seen(conn: sqlite3.Connection, book_id: str) -> dict[str, str]:
    """The renderings in the glossary now (``ja`` → ``zh``): what the house style is chosen with."""
    return {g["source_term"]: g["target_term"] for g in conn.execute(
        f"SELECT source_term, target_term FROM glossary WHERE {SERIES_SCOPE}", (book_id,)) if g["target_term"]}


def follow_renames(conn: sqlite3.Connection, book_id: str, seen: dict[str, str]) -> dict[str, str]:
    """Naming came after the house style (ADR-053) and may render a name differently from what the style saw. The style
    is asked not to write renderings of names (ADR-130); where it did, the old one is replaced with the new one, in the
    model-chosen rules and voices alike, so the translator is never told two names. A plain string replacement, like a
    rename (``translation/rename.py``): nothing is judged. A person's style is not touched. An old rendering of one
    character is also part of other words (「米」 in 「米飯」): it is replaced only where it stands alone in quotes in a
    text that also has the source form. Returns old → new (what naming changed)."""
    style = load_style(conn, book_id)
    if not style.auto or not (style.voices or style.rules):
        return {}
    now = names_seen(conn, book_id)
    moved = [(ja, old, now[ja]) for ja, old in seen.items() if now.get(ja) and now[ja] != old]
    if not moved:
        return {}
    whole = {old: new for _, old, new in moved if len(old) >= 2}
    # one pass, longest first: a new name that contains an old one is not replaced twice
    pattern = re.compile("|".join(re.escape(o) for o in sorted(whole, key=len, reverse=True))) if whole else None

    def renamed(text: str) -> str:
        out = pattern.sub(lambda m: whole[m.group(0)], text) if pattern else text
        for ja, old, new in moved:
            if len(old) == 1 and ja in text:
                out = re.sub(f"(?<=[「『]){re.escape(old)}(?=[」』])", lambda _, new=new: new, out)  # type: ignore[misc]
        return out

    def both(x: Any) -> Any:
        return x.model_copy(update={"voices": {who: renamed(t) for who, t in x.voices.items()},
                                    "rules": [renamed(t) for t in x.rules]})

    after = both(style).model_copy(update={"volumes": {b: both(v) for b, v in style.volumes.items()}})
    if after != style:
        save_style(conn, book_id, after)
    return {old: new for _, old, new in moved}
