"""Memory repository: characters, utterances, speech examples, facts, summaries, props."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any

from ..analysis.dialogue import speech_profile
from ..series import SERIES_SCOPE
from .db import utcnow


def character_id_for(book_id: str, name_ja: str) -> str:
    return "c_" + hashlib.sha256(f"{book_id}|{name_ja}".encode()).hexdigest()[:12]


def fact_id_for(book_id: str, scene_id: str, n: int, text: str) -> str:
    return "f_" + hashlib.sha256(f"{book_id}|{scene_id}|{n}|{text}".encode()).hexdigest()[:12]


def utterance_id_for(unit_id: str, quote_index: int) -> str:
    return f"q_{unit_id[2:]}_{quote_index}"


def characters(conn: sqlite3.Connection, book_id: str) -> list[sqlite3.Row]:
    return conn.execute(f"SELECT * FROM characters WHERE {SERIES_SCOPE} ORDER BY known_from_ordinal", (book_id,)).fetchall()


# A card a name finds (ADR-103): named so — not one known only by words other cards have (``label``), and not one
# of another time (``period``), which is found by its id. Every lookup of a card by a name or a form uses this.
FINDABLE = "label='' AND period IS NULL"


def findable(c: Any) -> bool:
    return not label_of(c) and period_of(c) is None


def alias_map(rows: list[sqlite3.Row]) -> dict[str, str]:
    """name/alias (ja) → character id. Earlier-known characters win on collisions; a card named so wins over one known
    only by other cards' words (ADR-103); a card for someone of another time (``period``) is never the one its words
    find — the words name the person of the story's present, the other is found by its id."""
    out: dict[str, str] = {}
    for r in sorted(rows, key=lambda r: bool(label_of(r))):
        if period_of(r) is not None:
            continue
        for name in [r["canonical_name"], *json.loads(r["aliases_json"])]:
            if name and name not in out:
                out[name] = r["id"]
    return out


def upsert_character(conn: sqlite3.Connection, book_id: str, name_ja: str, *, name_zh: str | None,
                     aliases: list[str], unit_id: str, ordinal: int, origin: str) -> tuple[str, bool]:
    # a labelled card (ADR-103) is never the card a name finds: it is someone known by words other cards have
    row = conn.execute(f"SELECT * FROM characters WHERE {SERIES_SCOPE} AND canonical_name=? AND {FINDABLE}",
                       (book_id, name_ja)).fetchone()
    cid = row["id"] if row else character_id_for(book_id, name_ja)
    if row:
        # seen earlier in the story (e.g. volume 1 translated after volume 2): move the first appearance back
        from ..series import pos

        if pos(conn, book_id, ordinal) < pos(conn, row["book_id"], row["known_from_ordinal"]):
            hold_forms(conn, row)  # its other forms stay where they were seen
            conn.execute("UPDATE characters SET book_id=?, known_from_unit_id=?, known_from_ordinal=?, updated_at=? "
                         "WHERE id=?", (book_id, unit_id, ordinal, utcnow(), row["id"]))
        old = json.loads(row["aliases_json"])
        merged = old + [a for a in aliases if a not in old and a != name_ja]
        if merged != old:
            conn.execute("UPDATE characters SET aliases_json=?, updated_at=? WHERE id=?",
                         (json.dumps(merged, ensure_ascii=False), utcnow(), cid))
        note_forms(conn, cid, [name_ja, *aliases], book_id, ordinal)  # seen here with the card
        return cid, False
    n = 1  # the id the name hashes to may be a card a name no longer finds (one of another time named so)
    while conn.execute("SELECT 1 FROM characters WHERE id=?", (cid,)).fetchone() is not None:
        n += 1
        cid = character_id_for(book_id, f"{name_ja}\0{n}")
    conn.execute(
        "INSERT INTO characters(id, book_id, canonical_name, display_name_zh, aliases_json, known_from_unit_id, "
        "known_from_ordinal, status, origin, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (cid, book_id, name_ja, name_zh, json.dumps([a for a in aliases if a != name_ja], ensure_ascii=False),
         unit_id, ordinal, "partial", origin, utcnow(), utcnow()))
    note_forms(conn, cid, [name_ja, *aliases], book_id, ordinal)
    return cid, True


def seen_earlier(conn: sqlite3.Connection, cid: str, form: str, book_id: str, unit_id: str, ordinal: int) -> None:
    """A card first known later is met here by ``form`` (a re-read: the same person found earlier): the card is known
    from here, and so is that form — its other forms keep the positions they were first seen at, so a name or alias
    the book gives only later is not shown early (ADR-103)."""
    from ..series import pos

    row = conn.execute("SELECT * FROM characters WHERE id=?", (cid,)).fetchone()
    if row is None:
        return
    if pos(conn, book_id, ordinal) < pos(conn, row["book_id"], row["known_from_ordinal"]):
        hold_forms(conn, row)  # the forms held so far keep the card's old position, not the new
        conn.execute("UPDATE characters SET book_id=?, known_from_unit_id=?, known_from_ordinal=?, updated_at=? "
                     "WHERE id=?", (book_id, unit_id, ordinal, utcnow(), cid))
    note_forms(conn, cid, [form], book_id, ordinal)


def note_forms(conn: sqlite3.Connection, cid: str, forms: list[str], book_id: str, ordinal: int) -> None:
    """Where each name form was first seen with this card (``character_forms``): a form is shown from there, not from
    wherever the card's first appearance moves (ADR-103). The earliest position is kept."""
    from ..series import pos

    for f in dict.fromkeys(x for x in forms if x):
        row = conn.execute("SELECT book_id, ordinal FROM character_forms WHERE character_id=? AND form=?",
                           (cid, f)).fetchone()
        if row is None:
            conn.execute("INSERT INTO character_forms(character_id, form, book_id, ordinal) VALUES (?,?,?,?)",
                         (cid, f, book_id, ordinal))
        elif pos(conn, book_id, ordinal) < pos(conn, row[0], row[1]):
            conn.execute("UPDATE character_forms SET book_id=?, ordinal=? WHERE character_id=? AND form=?",
                         (book_id, ordinal, cid, f))


def note_description(conn: sqlite3.Connection, cid: str, text: str, *, book_id: str, scene_id: str | None,
                     ordinal: int, kind: str = "model_label") -> None:
    """The model's own description of a person (「人攫いの指示役の男」 for someone the book does not name, ADR-101):
    an earlier reading by the model, not the book's words — never a name, an alias, evidence or a glossary term.
    Kept with the card (``character_notes``) and shown from where it was written; it tells cards with the same name
    apart (ADR-103)."""
    if text.strip():
        conn.execute("INSERT INTO character_notes(character_id, book_id, scene_id, ordinal, kind, text, created_at) "
                     "VALUES (?,?,?,?,?,?,?)", (cid, book_id, scene_id, ordinal, kind, text.strip()[:60], utcnow()))


def hold_forms(conn: sqlite3.Connection, row: Any) -> None:
    """Forms a card holds without a position of their own: seen with the card where it is known from now."""
    held = {r[0] for r in conn.execute("SELECT form FROM character_forms WHERE character_id=?", (row["id"],))}
    for f in [row["canonical_name"], *json.loads(row["aliases_json"] or "[]")]:
        if f and f not in held:
            note_forms(conn, row["id"], [f], row["book_id"], row["known_from_ordinal"])


def fold_card_records(conn: sqlite3.Connection, keep_id: str, drop_id: str) -> None:
    """A card folded into another: its forms keep where they were first seen, its notes come along."""
    for f, b, o in conn.execute("SELECT form, book_id, ordinal FROM character_forms WHERE character_id=?",
                                (drop_id,)).fetchall():
        if not placeholder_name(f):
            note_forms(conn, keep_id, [f], b, o)
    conn.execute("DELETE FROM character_forms WHERE character_id=?", (drop_id,))
    conn.execute("UPDATE character_notes SET character_id=? WHERE character_id=?", (keep_id, drop_id))
    for col in ("card_id", "other_id"):  # where a word two cards had was given (ADR-111): follows the kept card
        conn.execute(f"UPDATE OR IGNORE same_word_asked SET {col}=? WHERE {col}=?", (keep_id, drop_id))
    conn.execute("DELETE FROM same_word_asked WHERE card_id=? OR other_id=? OR card_id=other_id", (drop_id, drop_id))
    conn.execute("UPDATE OR IGNORE official_voice_examples SET character_id=? WHERE character_id=?", (keep_id, drop_id))
    conn.execute("DELETE FROM official_voice_examples WHERE character_id=?", (drop_id,))


def forget_card_records(conn: sqlite3.Connection, cid: str) -> None:
    conn.execute("DELETE FROM character_forms WHERE character_id=?", (cid,))
    conn.execute("DELETE FROM character_notes WHERE character_id=?", (cid,))
    conn.execute("DELETE FROM same_word_asked WHERE card_id=? OR other_id=?", (cid, cid))
    conn.execute("DELETE FROM official_voice_examples WHERE character_id=?", (cid,))


OTHER_PERSON = "另一人"  # the label of a card for someone of another time whose time the model did not give


def other_time_card(conn: sqlite3.Connection, book_id: str, words: str, period: str, *, unit_id: str, ordinal: int,
                    origin: str, key: str | None = None) -> tuple[str, bool]:
    """A person of another time (a past life's 「母親」): a labelled card like any person known by words other cards may
    have (``unconfirmed_card``), with the model's reading of the time on it (``period``). Not a path of its own and not
    found by its words and time: found again by its reading key only (ADR-103 實測三)."""
    return unconfirmed_card(conn, book_id, words, aliases=[], may_be=[], unit_id=unit_id, ordinal=ordinal,
                            is_group=False, origin=origin, key=key, period=period)


def next_label(conn: sqlite3.Connection, book_id: str, words: str) -> str:
    """The next number for a card named ``words`` (「3」: the third card known by these words), never one in use."""
    holders = sum(1 for c in characters(conn, book_id) if words == c["canonical_name"] or words in json.loads(
        c["aliases_json"] or "[]"))
    taken = {r[0] for r in conn.execute(f"SELECT label FROM characters WHERE {SERIES_SCOPE} AND canonical_name=?",
                                        (book_id, words))}
    n = max(holders, 1) + 1
    while str(n) in taken:
        n += 1
    return str(n)


def placeholder_name(name: str) -> bool:
    """The card name the program gives an unnamed first-person narrator (「（敘述者）」「（敘述者2）」, ADR-045)."""
    return name.startswith("（敘述者")


_DESC_PREFIX_RE = re.compile(
    r"^(?:ある|一人の|別の|近くの|次の|他の|すれ違った|命じられた|命令された|外に居る|十数名の|数名の|老いた|若い|年配の|ひときわ)"
)
_DESC_NOUN_RE = re.compile(
    r"(?:女性|男性|男|女|少女|少年|青年|老人|老婆|子供|子ども|人影|人物|者|生徒|職員|騎士|貴族|給仕|使用人|侍者|従者|執事|御者|兵士|店員|商人|作業員|文官|受験者|試験官)(?:たち|達|の二人|の男|の女|の一人)?$"
)
_DESC_MODIFIER_RE = re.compile(r"[のたるない].*(?:女性|男性|男|女|少女|少年|青年|老人|老婆|子供|子ども|人影|人物|者|生徒|職員|騎士|貴族|給仕|使用人|侍者|従者|執事|御者|兵士|店員|商人|作業員|文官|受験者|試験官)$")
_HONORIFIC_SUFFIX_RE = re.compile(r"(?:さん|ちゃん|くん|君|様|さま|殿|先生|教員|嬢|氏|先輩|閣下|陛下|殿下|お嬢様|お母様|お父様)$")


def is_descriptive_name(name: str) -> bool:
    """Whether ``name`` is a Japanese descriptive phrase rather than a proper name or concise role title."""
    s = name.strip()
    if not s or placeholder_name(s):
        return False
    if "・" in s or "･" in s or "·" in s:
        return False
    if _DESC_PREFIX_RE.match(s) and _DESC_NOUN_RE.search(s):
        return True
    if len(s) >= 5 and _DESC_MODIFIER_RE.search(s):
        return True
    return False


_GENERIC_EXTRA_RE = re.compile(
    r"^(?:女性|男性|若い|老いた|年配の|別の|他の)?"
    r"(?:兵士|騎士|貴族|給仕|侍者|使用人|職員|生徒|学生|クラスメイト|同級生|"
    r"民衆|村人|町人|住民|御者|作業員|文官|従者|付添人|取り巻き|受験者|"
    r"通行人|見物人|客|店員|護衛|衛兵)"
    r"(?:たち|達|の二人|の一人)?$"
)


def is_generic_extra_name(name: str) -> bool:
    """Whether ``name`` denotes a nameless background extra or generic crowd (not a proper name or key role)."""
    s = name.strip()
    if not s or placeholder_name(s):
        return False
    return is_descriptive_name(s) or bool(_GENERIC_EXTRA_RE.match(s))


def promote_character_name(conn: sqlite3.Connection, book_id: str, cid: str, new_name: str, *,
                           new_zh: str | None = None, ordinal: int | None = None) -> bool:
    """Upgrade a descriptive or placeholder ``canonical_name`` to a revealed proper name (spoiler-safe).

    Keeps the old descriptive phrase in ``aliases_json`` at its original first-seen ordinal (``hold_forms``)
    and records ``new_name`` at ``ordinal`` so earlier scenes never see the revealed name early.
    """
    new = new_name.strip()
    if not new or placeholder_name(new) or is_descriptive_name(new):
        return False
    c = conn.execute("SELECT * FROM characters WHERE id=?", (cid,)).fetchone()
    if c is None:
        return False
    old = str(c["canonical_name"])
    if old == new or not (is_descriptive_name(old) or placeholder_name(old)):
        return False
    # a word another card of the series has too, or known to name more than one person: whose name it is is not the
    # program's to say (taking it would also join the two cards' entities, and then the cards; ADR-121)
    from .entities import is_shared

    if is_shared(conn, book_id, new) or conn.execute(
            f"SELECT 1 FROM characters WHERE {SERIES_SCOPE} AND id!=? AND (canonical_name=? OR "
            "EXISTS (SELECT 1 FROM json_each(aliases_json) WHERE value=?))", (book_id, cid, new, new)).fetchone():
        return False
    hold_forms(conn, c)
    if ordinal is not None:
        note_forms(conn, cid, [new], book_id, ordinal)
    aliases = [a for a in json.loads(c["aliases_json"] or "[]") if a and a != new]
    if old and old not in aliases and not placeholder_name(old):
        aliases.append(old)
    zh = new_zh
    if not zh:
        g = conn.execute(f"SELECT target_term FROM glossary WHERE {SERIES_SCOPE} AND source_term=? "
                         "ORDER BY verified DESC, id LIMIT 1", (book_id, new)).fetchone()
        zh = g[0] if g and g[0] else c["display_name_zh"]
    conn.execute("UPDATE characters SET canonical_name=?, display_name_zh=?, aliases_json=?, updated_at=? WHERE id=?",
                 (new, zh, json.dumps(aliases, ensure_ascii=False), utcnow(), cid))
    follow_name(conn, book_id, old, new)
    # Unify glossary entity links when both old descriptive name and new real name are registered under different entities
    g_old = conn.execute(f"SELECT entity_id FROM glossary WHERE {SERIES_SCOPE} AND source_term=?",
                         (book_id, old)).fetchone()
    g_new = conn.execute(f"SELECT entity_id FROM glossary WHERE {SERIES_SCOPE} AND source_term=?",
                         (book_id, new)).fetchone()
    if g_old and g_new and g_old[0] and g_new[0] and g_old[0] != g_new[0]:
        from .entities import merge_into

        merge_into(conn, book_id, old, new, "alias", None)
    return True


def follow_name(conn: sqlite3.Connection, book_id: str, old: str, new: str) -> None:
    """The house style keeps each person's way of speaking under the card's Japanese name: renamed with the card
    (unless another card still goes by the old name)."""
    from .style import rename_voice

    if old != new and not conn.execute(f"SELECT 1 FROM characters WHERE {SERIES_SCOPE} AND canonical_name=?",
                                       (book_id, old)).fetchone():
        rename_voice(conn, book_id, old, new)


def label_of(c: Any) -> str:
    return str(c["label"] or "") if "label" in c.keys() else ""


def period_of(c: Any) -> str | None:
    """The model's reading of the time a card's person lives in (another person of another time, ADR-101): None for
    the story's present, "" for another person whose time was not given."""
    return c["period"] if "period" in c.keys() else None


def model_name(c: Any) -> str:
    """How a task names a card to a model: its Chinese or Japanese name, and for someone of another time the model's
    reading of that time (「母親〔前世〕」) — a note on who this is, not a name form (ADR-103)."""
    name = c["display_name_zh"] or c["canonical_name"]
    when = period_of(c)
    return name if when is None else f"{name}〔{when or OTHER_PERSON}〕"


def unconfirmed_card(conn: sqlite3.Connection, book_id: str, words: str, *, aliases: list[str], may_be: list[str],
                     unit_id: str, ordinal: int, is_group: bool, origin: str,
                     key: str | None = None, period: str | None = None) -> tuple[str, bool]:
    """A card for a person the model reads as new but knows only by words other cards have (several unnamed mothers,
    each 「母親」 in the book): named by those words, as the book names them, and marked as maybe one of ``may_be`` —
    the second look asks the model which, or whether someone else (ADR-103). The program does not pick.

    Its ``label`` (「3」: the third card known by these words when it was made) only tells the cards apart where a
    person picks among them (``card_label``); it is not the book's words, so it is never a name or an alias, never a
    glossary term and never sent as a name.

    ``key`` names the proposal within its reading (the scene, the words, and which of that reading's proposals with
    these words it is): reading the scene again finds the same card for the same proposal, and two people the same
    reading gives the same words stay two cards. Found again, the card takes the re-read's aliases; the cards a
    "different" answer was about (``not_same_json``) stay answered, and only cards not asked about are marked.
    Returns (id, created)."""
    # the card the proposal became — or the card it was later merged into (a confirmed match, a revealed name), which
    # keeps the keys of the cards folded into it
    row = conn.execute(f"SELECT * FROM characters WHERE {SERIES_SCOPE} AND EXISTS (SELECT 1 FROM "
                       "json_each(reading_keys_json) WHERE value=?)", (book_id, key)).fetchone() if key else None
    if row is not None:
        cid = str(row["id"])
        answered = set(json.loads(row["not_same_json"] or "[]"))
        old = json.loads(row["aliases_json"] or "[]")
        merged = old + [a for a in dict.fromkeys([words, *aliases]) if a not in old and a != row["canonical_name"]]
        # never its own candidate; the cards an answer was about stay answered: no mark is left with nothing to ask
        conn.execute("UPDATE characters SET may_be_json=?, aliases_json=?, period=?, updated_at=? WHERE id=?",
                     (json.dumps([x for x in may_be if x not in answered and x != cid]),
                      json.dumps(merged, ensure_ascii=False), period, utcnow(), cid))
        note_forms(conn, cid, [words, *aliases], book_id, ordinal)
        return cid, False
    n = next_label(conn, book_id, words)
    cid = character_id_for(book_id, f"{words}\0{n}")
    while conn.execute("SELECT 1 FROM characters WHERE id=?", (cid,)).fetchone() is not None:
        cid = character_id_for(book_id, f"{words}\0{n}\0{cid}")
    g_zh = conn.execute(f"SELECT target_term FROM glossary WHERE {SERIES_SCOPE} AND source_term=? "
                        "ORDER BY verified DESC, id LIMIT 1", (book_id, words)).fetchone()
    init_zh = g_zh[0] if g_zh and g_zh[0] else None
    if not init_zh:
        c_zh = conn.execute(f"SELECT display_name_zh FROM characters WHERE {SERIES_SCOPE} AND canonical_name=? "
                            "AND display_name_zh IS NOT NULL LIMIT 1", (book_id, words)).fetchone()
        init_zh = c_zh[0] if c_zh and c_zh[0] else None
    conn.execute(
        "INSERT INTO characters(id, book_id, canonical_name, display_name_zh, aliases_json, known_from_unit_id, "
        "known_from_ordinal, status, origin, created_at, updated_at, is_group, label, may_be_json, reading_keys_json, "
        "period) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (cid, book_id, words, init_zh, json.dumps([a for a in aliases if a != words], ensure_ascii=False), unit_id,
         ordinal, "partial", origin, utcnow(), utcnow(), int(is_group), n, json.dumps(may_be),
         json.dumps([key] if key else []), period))
    note_forms(conn, cid, [words, *aliases], book_id, ordinal)
    return cid, True


def card_label(c: Any, name: str | None = None) -> str:
    """How a person picking among cards tells them apart (the web page, a report): the card's name, and for a card
    known by words other cards have, its number (「母親（3）」). Never sent to a model as a name, never a glossary term,
    never in a translation (ADR-103)."""
    shown = name or c["display_name_zh"] or c["canonical_name"]
    when = period_of(c)  # someone of another time: shown with the model's reading of the time (「母親（前世）」)
    label = (when or OTHER_PERSON) if when is not None else label_of(c)
    return f"{shown}（{label}）" if label else shown


def may_be(c: Any) -> list[str]:
    """The cards an unconfirmed card may be the same person as (ADR-103); empty once the second look answered."""
    return [str(x) for x in json.loads((c["may_be_json"] if "may_be_json" in c.keys() else None) or "[]")]


def not_same(conn: sqlite3.Connection, a: str, b: str) -> bool:
    """Was one of the two cards answered not to be the other (``not_same_json``, either side; ADR-107)?"""
    for x, y in ((a, b), (b, a)):
        row = conn.execute("SELECT not_same_json FROM characters WHERE id=?", (x,)).fetchone()
        if row is not None and y in json.loads(row[0] or "[]"):
            return True
    return False


def ensure_glossary(conn: sqlite3.Connection, book_id: str, source: str, target: str, *, category: str,
                    origin: str, first_unit_id: str | None, verified: bool = False) -> bool:
    if not source or not target:
        return False
    row = conn.execute(f"SELECT id FROM glossary WHERE {SERIES_SCOPE} AND source_term=?", (book_id, source)).fetchone()
    if row:
        return False
    conn.execute("INSERT INTO glossary(book_id, source_term, target_term, category, verified, origin, first_unit_id, "
                 "updated_at) VALUES (?,?,?,?,?,?,?,?)",
                 (book_id, source, target, category, int(verified), origin, first_unit_id, utcnow()))
    from .entities import ensure_entity

    ensure_entity(conn, book_id, source)
    refresh_readings(conn, book_id, [source])
    return True


def refresh_readings(conn: sqlite3.Connection, book_id: str, terms: list[str] | None = None) -> int:
    """Record on glossary entries (all of the series, or ``terms``) the readings the source annotates on them
    (``term_readings``: every reading on an occurrence of exactly the term, first appearance first), from the
    paragraphs of every volume of the series. A string match on the stored annotations; nothing is judged."""
    from ..epub.units import RUBY_OPEN, term_readings
    from ..series import scope_clause

    where, ids = scope_clause(conn, book_id, "u.book_id")
    texts = [r[0] for r in conn.execute(
        f"SELECT u.plain_text FROM units u JOIN books b ON b.id=u.book_id WHERE {where} AND u.kind IN ('text','heading') "
        "AND instr(u.plain_text, ?) > 0 ORDER BY b.volume_index, u.ordinal", (*ids, RUBY_OPEN))]
    rows = conn.execute(f"SELECT id, source_term, readings_json FROM glossary WHERE {SERIES_SCOPE}", (book_id,)).fetchall()
    n = 0
    for r in rows:
        if terms is not None and r["source_term"] not in terms:
            continue
        found = json.dumps(term_readings(texts, r["source_term"]), ensure_ascii=False)
        if found != r["readings_json"]:
            conn.execute("UPDATE glossary SET readings_json=? WHERE id=?", (found, r["id"]))
            n += 1
    return n


def readings_of(conn: sqlite3.Connection, book_id: str) -> dict[str, list[str]]:
    """Glossary term → the readings the source annotates on it (only terms that have some)."""
    return {r[0]: json.loads(r[1]) for r in conn.execute(
        f"SELECT source_term, readings_json FROM glossary WHERE {SERIES_SCOPE} AND readings_json!='[]'", (book_id,))}


def set_glossary(conn: sqlite3.Connection, book_id: str, source: str, target: str, *, category: str = "term",
                 verified: bool = True, note: str | None = None) -> dict[str, Any]:
    row = conn.execute(f"SELECT * FROM glossary WHERE {SERIES_SCOPE} AND source_term=?", (book_id, source)).fetchone()
    if row:
        conn.execute("UPDATE glossary SET target_term=?, verified=?, version=version+1, origin='user', note=?, "
                     "updated_at=? WHERE id=?", (target, int(verified), note, utcnow(), row["id"]))
        if row["category"] == "character" or category == "character":
            conn.execute(f"UPDATE characters SET display_name_zh=?, updated_at=? WHERE {SERIES_SCOPE} AND canonical_name=?",
                         (target, utcnow(), book_id, source))
        refresh_readings(conn, book_id, [source])
        return {"previous": row["target_term"], "version": row["version"] + 1}
    conn.execute("INSERT INTO glossary(book_id, source_term, target_term, category, verified, origin, note, updated_at) "
                 "VALUES (?,?,?,?,?,?,?,?)", (book_id, source, target, category, int(verified), "user", note, utcnow()))
    from .entities import ensure_entity

    ensure_entity(conn, book_id, source)
    refresh_readings(conn, book_id, [source])
    return {"previous": None, "version": 1}


def set_official_glossary(conn: sqlite3.Connection, book_id: str, source: str, target: str, *,
                          category: str = "term", first_unit_id: str | None = None,
                          note: str | None = None) -> bool:
    """Record an official-edition rendering (ADR-116): priority user > official > model.
    Never overwrites a human decision (origin='user'); supersedes automatic/model entries and marks verified=1."""
    from .entities import ensure_entity

    row = conn.execute(f"SELECT * FROM glossary WHERE {SERIES_SCOPE} AND source_term=?",
                       (book_id, source)).fetchone()
    # a person's choice of a name no glossary entry had is on the character's card and its proposal only
    if (row is not None and row["origin"] == "user") or conn.execute(
            f"SELECT 1 FROM naming_proposals WHERE {SERIES_SCOPE} AND kind='name' AND ref=? AND status='decided'",
            (book_id, source)).fetchone():
        return False
    if row is not None:
        conn.execute("UPDATE glossary SET target_term=?, category=?, verified=1, origin='official', "
                     "version=version+1, first_unit_id=COALESCE(first_unit_id, ?), note=?, updated_at=? WHERE id=?",
                     (target, category or row["category"], first_unit_id, note or row["note"], utcnow(), row["id"]))
    else:
        conn.execute("INSERT INTO glossary(book_id, source_term, target_term, category, verified, origin, "
                     "first_unit_id, note, updated_at) VALUES (?,?,?,?,1,'official',?,?,?)",
                     (book_id, source, target, category, first_unit_id, note, utcnow()))
    ensure_entity(conn, book_id, source)
    if category == "character":
        conn.execute(f"UPDATE characters SET display_name_zh=?, updated_at=? WHERE {SERIES_SCOPE} "
                     "AND canonical_name=?", (target, utcnow(), book_id, source))
    return True


def note_false_friend(conn: sqlite3.Connection, book_id: str, source: str, target: str, note: str, *,
                      first_unit_id: str | None = None) -> bool:
    """A kanji word the model found to read otherwise in Taiwan Chinese: its rendering as a glossary term, unverified
    and marked as the model's, with why. A person's entry, official entry and a verified name are left as they are."""
    row = conn.execute(f"SELECT * FROM glossary WHERE {SERIES_SCOPE} AND source_term=?", (book_id, source)).fetchone()
    if row is not None and (row["verified"] or row["category"] == "character" or row["origin"] in ("user", "official")):
        return False
    if row is not None:
        conn.execute("UPDATE glossary SET target_term=?, note=?, origin='model', version=version+1, updated_at=? "
                     "WHERE id=?", (target, note, utcnow(), row["id"]))
        return True
    conn.execute("INSERT INTO glossary(book_id, source_term, target_term, category, verified, origin, first_unit_id, "
                 "note, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (book_id, source, target, "term", 0, "model", first_unit_id, note, utcnow()))
    from .entities import ensure_entity

    ensure_entity(conn, book_id, source)
    refresh_readings(conn, book_id, [source])
    return True


def add_speech_example(conn: sqlite3.Connection, character_id: str, unit_id: str, utterance_id: str, raw: str,
                       status: str) -> None:
    conn.execute("INSERT OR IGNORE INTO speech_examples(character_id, unit_id, utterance_id, raw_text, "
                 "verification_status, created_at) VALUES (?,?,?,?,?,?)",
                 (character_id, unit_id, utterance_id, raw, status, utcnow()))


def remove_speech_examples_for(conn: sqlite3.Connection, utterance_id: str) -> None:
    conn.execute("DELETE FROM speech_examples WHERE utterance_id=?", (utterance_id,))


def refresh_profiles(conn: sqlite3.Connection, book_id: str) -> None:
    for c in characters(conn, book_id):
        ex = [r["raw_text"] for r in conn.execute(
            "SELECT raw_text FROM speech_examples WHERE character_id=? AND verification_status IN "
            "('explicit','human_verified') ORDER BY id", (c["id"],))]
        prof = speech_profile(ex) if ex else {}
        conn.execute("UPDATE characters SET speech_profile_json=? WHERE id=?",
                     (json.dumps(prof, ensure_ascii=False), c["id"]))


def reject(conn: sqlite3.Connection, book_id: str, scene_id: str | None, stage: str, item: Any, reason: str) -> None:
    conn.execute("INSERT INTO memory_rejections(book_id, scene_id, stage, item_json, reason, created_at) VALUES "
                 "(?,?,?,?,?,?)", (book_id, scene_id, stage, json.dumps(item, ensure_ascii=False, default=str),
                                   reason, utcnow()))


def merge_characters(conn: sqlite3.Connection, keep_id: str, drop_id: str) -> None:
    """Fold character ``drop_id`` into ``keep_id``: utterances, hypotheses, speech examples, facts and entity
    references follow; the dropped name becomes an alias; the earliest first appearance is kept."""
    if keep_id == drop_id:
        return
    keep = conn.execute("SELECT * FROM characters WHERE id=?", (keep_id,)).fetchone()
    drop = conn.execute("SELECT * FROM characters WHERE id=?", (drop_id,)).fetchone()
    if keep is None or drop is None:
        return
    for sql in ("UPDATE utterances SET speaker_id_nullable=? WHERE speaker_id_nullable=?",
                "UPDATE speaker_hypotheses SET candidate_character_id=? WHERE candidate_character_id=?",
                "UPDATE OR IGNORE speech_examples SET character_id=? WHERE character_id=?",
                "UPDATE facts SET subject=? WHERE subject=?",
                "UPDATE facts SET object_ref=? WHERE object_ref=?",
                "UPDATE facts SET source_viewpoint=? WHERE source_viewpoint=?",  # whose belief it is
                "UPDATE relation_notes SET a_id=? WHERE a_id=?",
                "UPDATE relation_notes SET b_id=? WHERE b_id=?",
                "UPDATE OR IGNORE relations SET a_id=? WHERE a_id=?",
                "UPDATE OR IGNORE relations SET b_id=? WHERE b_id=?",
                "UPDATE entities SET character_id=? WHERE character_id=?",
                "UPDATE OR IGNORE group_members SET group_id=? WHERE group_id=?",
                "UPDATE OR IGNORE group_members SET member_id=? WHERE member_id=?"):
        conn.execute(sql, (keep_id, drop_id))
    conn.execute("DELETE FROM speech_examples WHERE character_id=?", (drop_id,))
    conn.execute("DELETE FROM group_members WHERE group_id=? OR member_id=? OR group_id=member_id", (drop_id, drop_id))
    # duplicates of kept ones, and what the two were to each other (one person is no one's 「同一人」)
    conn.execute("DELETE FROM relations WHERE a_id=? OR b_id=? OR (a_id=b_id AND a_id=?)", (drop_id, drop_id, keep_id))
    # impressions: the kept card's stretches stay; the dropped card's come over only when the kept one has none (two
    # cards' stretches laid over each other would give a scene the wrong voice)
    if conn.execute("SELECT 1 FROM character_impressions WHERE character_id=? LIMIT 1", (keep_id,)).fetchone():
        conn.execute("DELETE FROM character_impressions WHERE character_id=?", (drop_id,))
    else:
        conn.execute("UPDATE character_impressions SET character_id=? WHERE character_id=?", (keep_id, drop_id))
    conn.execute("UPDATE characters SET is_narrator=1 WHERE id=? AND ?", (keep_id, int(drop["is_narrator"] or 0)))
    conn.execute("UPDATE prop_states SET holder_character_id=? WHERE holder_character_id=?", (keep_id, drop_id))
    _merge_address(conn, keep_id, drop_id)
    # who a line is said to (a list of ids) and how a form was judged (the second look's usage of a form of address)
    for row in conn.execute("SELECT id, addressee_ids_json FROM utterances WHERE addressee_ids_json LIKE ?",
                            (f'%"{drop_id}"%',)).fetchall():
        ids = [keep_id if x == drop_id else x for x in json.loads(row["addressee_ids_json"] or "[]")]
        conn.execute("UPDATE utterances SET addressee_ids_json=? WHERE id=?", (json.dumps(list(dict.fromkeys(ids))), row["id"]))
    for col in ("speaker_id", "addressee_id"):
        # a person's judgment on the dropped card wins over an automatic one on the kept card
        for h in conn.execute(f"SELECT * FROM address_usage WHERE {col}=? AND origin='human'", (drop_id,)).fetchall():
            sp = keep_id if h["speaker_id"] == drop_id else h["speaker_id"]
            ad = keep_id if h["addressee_id"] == drop_id else h["addressee_id"]
            conn.execute("DELETE FROM address_usage WHERE speaker_id=? AND addressee_id=? AND form_ja=? AND origin!='human'",
                         (sp, ad, h["form_ja"]))
        conn.execute(f"UPDATE OR IGNORE address_usage SET {col}=? WHERE {col}=?", (keep_id, drop_id))
    conn.execute("DELETE FROM address_usage WHERE speaker_id=? OR addressee_id=?", (drop_id, drop_id))  # duplicates
    g_keep = conn.execute("SELECT 1 FROM character_gender WHERE character_id=?", (keep_id,)).fetchone()
    g_drop = conn.execute("SELECT * FROM character_gender WHERE character_id=?", (drop_id,)).fetchone()
    if g_drop is not None:
        if g_keep is None:
            conn.execute("UPDATE character_gender SET character_id=? WHERE character_id=?", (keep_id, drop_id))
        else:
            set_gender(conn, g_drop["book_id"], keep_id, g_drop["gender"], ordinal=g_drop["ordinal"],
                       quote=g_drop["evidence_quote"], origin=g_drop["origin"], certainty=g_drop["certainty"],
                       basis=g_drop["basis"])
            if g_drop["hint_ordinal"] is not None:
                set_gender(conn, g_drop["hint_book_id"], keep_id, g_drop["gender"], ordinal=g_drop["hint_ordinal"],
                           quote=g_drop["hint_quote"], origin="llm", certainty="inferred")
            conn.execute("DELETE FROM character_gender WHERE character_id=?", (drop_id,))
    # scene states and naming proposals refer to characters by id
    for rid, blob in conn.execute("SELECT rowid, state_json FROM scenes WHERE instr(state_json, ?) > 0",
                                  (drop_id,)).fetchall():
        conn.execute("UPDATE scenes SET state_json=? WHERE rowid=?", (blob.replace(drop_id, keep_id), rid))
    conn.execute("UPDATE naming_proposals SET ref=? WHERE kind='character' AND ref=?", (keep_id, drop_id))
    aliases = json.loads(keep["aliases_json"])
    for a in [drop["canonical_name"], *json.loads(drop["aliases_json"])]:
        # the unnamed narrator's placeholder (「（敘述者）」) is the program's, never a name of the person (ADR-103)
        if a and a != keep["canonical_name"] and a not in aliases and not placeholder_name(a):
            aliases.append(a)
    conn.execute("UPDATE characters SET aliases_json=?, updated_at=? WHERE id=?",
                 (json.dumps(aliases, ensure_ascii=False), utcnow(), keep_id))
    from ..series import pos

    # each card's forms keep where they were seen: the kept card moving earlier does not show its own names early
    hold_forms(conn, keep)
    hold_forms(conn, drop)
    if pos(conn, drop["book_id"], drop["known_from_ordinal"]) < pos(conn, keep["book_id"], keep["known_from_ordinal"]):
        conn.execute("UPDATE characters SET book_id=?, known_from_unit_id=?, known_from_ordinal=? WHERE id=?",
                     (drop["book_id"], drop["known_from_unit_id"], drop["known_from_ordinal"], keep_id))
    fold_card_records(conn, keep_id, drop_id)
    conn.execute("DELETE FROM characters WHERE id=?", (drop_id,))
    if label_of(keep) and not label_of(drop) and not conn.execute(
            "SELECT 1 FROM characters WHERE book_id=? AND canonical_name=? AND label=''",
            (keep["book_id"], drop["canonical_name"])).fetchone():
        # a card known only by other cards' words that absorbs a named card is that person: it takes the name (still
        # shown only from where the name was first seen with it) and is no longer one of several (ADR-103)
        now = json.loads(conn.execute("SELECT aliases_json FROM characters WHERE id=?", (keep_id,)).fetchone()[0])
        renamed = [a for a in [keep["canonical_name"], *now] if a != drop["canonical_name"]]
        conn.execute("UPDATE characters SET canonical_name=?, display_name_zh=coalesce(?, display_name_zh), label='', "
                     "aliases_json=?, updated_at=? WHERE id=?",
                     (drop["canonical_name"], drop["display_name_zh"],
                      json.dumps(list(dict.fromkeys(renamed)), ensure_ascii=False), utcnow(), keep_id))
    # a way of speaking the house style gave the dropped card is the person's (ADR-121)
    who = conn.execute("SELECT canonical_name FROM characters WHERE id=?", (keep_id,)).fetchone()[0]
    for was in dict.fromkeys((drop["canonical_name"], keep["canonical_name"])):
        follow_name(conn, keep["book_id"], was, who)
    # the proposals the dropped card was made for are the kept card's now (reading the scene again finds it), and so are
    # the cards it was answered not to be
    row = conn.execute("SELECT reading_keys_json, not_same_json FROM characters WHERE id=?", (keep_id,)).fetchone()
    for col, have in (("reading_keys_json", row[0]), ("not_same_json", row[1])):
        both = [x for x in dict.fromkeys([*json.loads(have or "[]"), *json.loads(drop[col] or "[]")])
                if x not in (keep_id, drop_id)]
        conn.execute(f"UPDATE characters SET {col}=? WHERE id=?", (json.dumps(both, ensure_ascii=False), keep_id))
    # cards marked as maybe the dropped one (ADR-103) may now be the kept one, and an answer about the dropped one is
    # about the kept one; a card is never maybe itself
    for col in ("may_be_json", "not_same_json"):
        for row in conn.execute(f"SELECT id, {col} FROM characters WHERE instr({col}, ?) > 0", (drop_id,)).fetchall():
            ids = [keep_id if x == drop_id else x for x in json.loads(row[1])]
            conn.execute(f"UPDATE characters SET {col}=?, updated_at=? WHERE id=?",
                         (json.dumps([x for x in dict.fromkeys(ids) if x != row[0]]), utcnow(), row[0]))
    refresh_profiles(conn, keep["book_id"])


def drop_aliases(conn: sqlite3.Connection, character_id: str, forms: list[str]) -> None:
    """These forms no longer name the character (a merge judged wrong): out of its aliases and name links."""
    row = conn.execute("SELECT * FROM characters WHERE id=?", (character_id,)).fetchone()
    if row is None:
        return
    gone = set(forms)
    aliases = [a for a in json.loads(row["aliases_json"] or "[]") if a not in gone]
    conn.execute("UPDATE characters SET aliases_json=?, updated_at=? WHERE id=?",
                 (json.dumps(aliases, ensure_ascii=False), utcnow(), character_id))
    conn.executemany("DELETE FROM character_forms WHERE character_id=? AND form=?", [(character_id, f) for f in gone])
    conn.executemany("UPDATE entity_links SET status='rejected' WHERE book_id=? AND term=? AND target_term=?",
                     [(row["book_id"], f, row["canonical_name"]) for f in gone])
    refresh_profiles(conn, row["book_id"])


def set_gender(conn: sqlite3.Connection, book_id: str, character_id: str, gender: str, *, ordinal: int,
               quote: str | None, origin: str, certainty: str = "explicit", basis: str | None = None) -> str:
    """Record a character's gender. ``explicit``: the text states it (彼女, 少年 …, or the narration places
    them: 女子高生, a uniform skirt, counted among the girls); ``inferred``: speech style or similar. Explicit
    evidence outranks inferred; the earliest evidence of the same rank is kept (visible from there on);
    disagreeing evidence of the same rank makes it 'conflict' (shown to no one). An inferred gender that explicit
    evidence further on bears out stays known, as inferred, from where it was first read (``hint_*``, ADR-125). A human
    setting wins over everything. ``basis`` is what kind of evidence the model read it from (stated, described, belief,
    inferred), kept with the evidence it describes. Returns the stored value."""
    from ..series import pos

    rank = {"inferred": 0, "explicit": 1, "human": 2}
    new_rank = rank["human"] if origin == "human" else rank.get(certainty, 0)
    row = conn.execute("SELECT * FROM character_gender WHERE character_id=?", (character_id,)).fetchone()
    old_rank = -1 if row is None else rank["human"] if row["origin"] == "human" else rank.get(row["certainty"], 1)

    here = pos(conn, book_id, ordinal)

    def put(hint: tuple[str, int, str | None] | None = None) -> None:
        conn.execute("INSERT OR REPLACE INTO character_gender(character_id, gender, book_id, ordinal, evidence_quote, "
                     "origin, updated_at, certainty, basis, hint_book_id, hint_ordinal, hint_quote) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     (character_id, gender, book_id, ordinal, (quote or "")[:200] or None, origin, utcnow(),
                      "explicit" if origin == "human" else certainty, None if origin == "human" else basis,
                      *(hint or (None, None, None))))

    if row is None or new_rank > old_rank or origin == "human":
        borne_out = row is not None and origin != "human" and row["gender"] == gender and \
            pos(conn, row["book_id"], row["ordinal"]) < here
        put((row["book_id"], row["ordinal"], row["evidence_quote"]) if borne_out else None)
        return gender
    if new_rank < old_rank or row["gender"] == "conflict":
        if row["gender"] == gender and row["origin"] != "human" and here < _gender_from(conn, row):
            conn.execute("UPDATE character_gender SET hint_book_id=?, hint_ordinal=?, hint_quote=? WHERE character_id=?",
                         (book_id, ordinal, (quote or "")[:200] or None, character_id))
        return str(row["gender"])
    if row["gender"] != gender:
        conn.execute("UPDATE character_gender SET gender='conflict', updated_at=? WHERE character_id=?",
                     (utcnow(), character_id))
        return "conflict"
    if here < pos(conn, row["book_id"], row["ordinal"]):
        if here <= _gender_from(conn, row):  # nothing comes before it any more
            conn.execute("UPDATE character_gender SET hint_book_id=NULL, hint_ordinal=NULL, hint_quote=NULL WHERE "
                         "character_id=?", (character_id,))
        conn.execute("UPDATE character_gender SET book_id=?, ordinal=?, evidence_quote=?, basis=?, updated_at=? "
                     "WHERE character_id=?", (book_id, ordinal, (quote or "")[:200] or None, basis, utcnow(), character_id))
    return gender


def _gender_from(conn: sqlite3.Connection, row: sqlite3.Row) -> tuple[float, int]:
    """Where the gender is first known, by whatever evidence."""
    from ..series import pos

    if row["hint_ordinal"] is not None:
        return pos(conn, row["hint_book_id"], row["hint_ordinal"])
    return pos(conn, row["book_id"], row["ordinal"])


def gender_at(conn: sqlite3.Connection, character_id: str, hz: tuple[float, int]) -> str | None:
    """'female' / 'male' once the evidence has appeared by position ``hz``; None if unknown, later or in conflict."""
    g = gender_view(conn, character_id, hz)
    return g[0] if g else None


def gender_view(conn: sqlite3.Connection, character_id: str, hz: tuple[float, int]) -> tuple[str, str] | None:
    """(gender, certainty) visible at ``hz``, or None. What kind of evidence it rests on: ``gender_basis``."""
    from ..series import pos

    row = conn.execute("SELECT * FROM character_gender WHERE character_id=?", (character_id,)).fetchone()
    if row is None or row["gender"] not in ("female", "male") or _gender_from(conn, row) > hz:
        return None
    return str(row["gender"]), str(row["certainty"]) if pos(conn, row["book_id"], row["ordinal"]) <= hz else "inferred"


def gender_stated(conn: sqlite3.Connection, character_id: str, hz: tuple[float, int]) -> str | None:
    """The gender the source states somewhere, from the first sign of it on: a scene may only suggest what a later one
    writes out. For checks made after the book was read, which another look decides (with ``gender_hint``); the cards say
    「inferred」 there."""
    g = gender_view(conn, character_id, hz)
    whole = gender_view(conn, character_id, (float("inf"), 1 << 62))
    return g[0] if g and whole and whole[1] == "explicit" else None


def gender_hint(conn: sqlite3.Connection, character_id: str, hz: tuple[float, int]) -> str | None:
    """The words the gender was first read from, while nothing up to ``hz`` states it yet (it is stated further on)."""
    from ..series import pos

    row = conn.execute("SELECT * FROM character_gender WHERE character_id=?", (character_id,)).fetchone()
    if row is None or row["hint_ordinal"] is None or pos(conn, row["book_id"], row["ordinal"]) <= hz:
        return None
    return str(row["hint_quote"] or "")


def gender_basis(conn: sqlite3.Connection, character_id: str) -> str | None:
    """``described`` (the narration shows it: attire, a gendered role, group or place) or ``belief`` (someone takes
    them so): kinds of evidence a later scene can overturn (dressed as the other sex, a disguise), so the translation
    and proofreading cards say so; None for a gender stated outright, inferred (already marked), or set by a person."""
    row = conn.execute("SELECT basis, origin FROM character_gender WHERE character_id=?", (character_id,)).fetchone()
    if row is None or row["origin"] == "human" or row["basis"] not in ("described", "belief"):
        return None
    return str(row["basis"])


def character_basics(conn: sqlite3.Connection, character_id: str, hz: tuple[float, int] | None = None) -> dict[str, Any]:
    """The facts about a character every task gets with the name (one place, so no task leaves them out): gender
    (「female (inferred)」 when only inferred), whether this is the first-person narrator, the other name forms.
    ``hz``: what is known by that point; None after the book is read."""
    c = conn.execute("SELECT * FROM characters WHERE id=?", (character_id,)).fetchone()
    if c is None:
        return {}
    out: dict[str, Any] = {}
    if g := gender_view(conn, character_id, hz or (float("inf"), 1 << 62)):
        out["gender"] = g[0] if g[1] == "explicit" else f"{g[0]} (inferred)"
    if c["is_narrator"]:
        out["narrator"] = True
    if aliases := json.loads(c["aliases_json"] or "[]")[:6]:
        out["aliases_ja"] = aliases
    return out


def at_period(text: str, period: str) -> str:
    """A relation word with the time it holds in (「前世：長官」): every task that shows the relation shows when, so
    the subordinate of a past life is not taken for one in the story's present."""
    return f"{period}：{text}" if period and text else text


def qualified_fact(f: Any, text: str, names: dict[str, str]) -> str:
    """``text`` (a fact as a task reads it) with whose view it is and how sure, so that a belief or a guess is never
    passed on as a plain fact: 「〔米娜認為〕海斗是她哥哥（推測）」, not 「海斗是她哥哥」."""
    pre = ""
    if f["fact_type"] == "character_belief":
        who = f["source_viewpoint"]
        pre = f"〔{names.get(who, who) if who else '某個角色'}認為〕"
    elif f["fact_type"] == "narrator_claim":
        pre = "〔敘述者的說法〕"
    if "period" in f.keys() and f["period"]:
        pre = f"〔{f['period']}〕" + pre  # 〔前世〕: not the story's present
    return pre + text + ("" if f["certainty"] == "explicit" else "（推測）")


def relation_guess(r: Any) -> str:
    """「（推測）」 after a relation read from the story rather than stated in it (none for older rows without one)."""
    return "（推測）" if r["certainty"] == "inferred" else ""


def speaker_changed_addressees(conn: sqlite3.Connection, utterance_id: str, speaker: str | None) -> None:
    """A line's speaker was changed: the new speaker is not among the people it is said to, and who it is said to was
    read with the old speaker in mind — an inference now."""
    row = conn.execute("SELECT addressee_ids_json FROM utterances WHERE id=?", (utterance_id,)).fetchone()
    if row is None:
        return
    to = [x for x in json.loads(row[0] or "[]") if x != speaker]
    conn.execute("UPDATE utterances SET addressee_ids_json=?, addressee_status=? WHERE id=?",
                 (json.dumps(to), "inferred" if to else None, utterance_id))


def impressions_of(conn: sqlite3.Connection, character_id: str) -> list[sqlite3.Row]:
    """A character's impression stretches, in story order (ADR-060)."""
    return conn.execute(
        "SELECT ci.* FROM character_impressions ci LEFT JOIN books b ON b.id=ci.book_id "
        "WHERE ci.character_id=? ORDER BY coalesce(b.volume_index, 1.0), ci.since_ordinal, ci.id",
        (character_id,)).fetchall()


def impression_at(conn: sqlite3.Connection, character_id: str, upto: int | None, *,
                  book_id: str | None = None) -> dict[str, Any] | None:
    """The impression in force at ``upto`` (None: after the book): the latest stretch of the story's present begun by
    then — or the earliest, as the way of speaking to start from, before any has begun. Personality and role only once
    the evidence they rest on is reached (what they say may come later in the story). A stretch about another time is
    given with that time, once begun. When ``book_id`` is given, compares ``(volume_index, ordinal)`` across the
    series and never leaks stretches from later volumes."""
    rows = impressions_of(conn, character_id)
    if not rows:
        return None
    if book_id is not None:
        from ..series import pos, scope_ids, volume_of, volumes

        allowed = set(scope_ids(conn, book_id))
        vols = volumes(conn)
        cur_vol = volume_of(conn, book_id)
        hz = pos(conn, book_id, upto) if upto is not None else (cur_vol, 1 << 62)

        def at(row: sqlite3.Row, col: str) -> tuple[float, int]:
            return (vols.get(row["book_id"], 1.0), int(row[col]))

        rows = [r for r in rows if r["book_id"] in allowed and vols.get(r["book_id"], 1.0) <= cur_vol]
        if not rows:
            return None
        now = [r for r in rows if not r["period"]]
        begun = [r for r in now if upto is None or at(r, "since_ordinal") <= hz]
        r = begun[-1] if begun else (now[0] if now else rows[0])
        out: dict[str, Any] = {"voice": r["voice"]}
        if upto is None or at(r, "revealed_ordinal") <= hz:
            out.update(personality=r["personality"], role=r["role"])
        if r["voice_toward"] and (
                upto is None or (vols.get(r["book_id"], 1.0), int(r["toward_revealed_ordinal"] or 0)) <= hz):
            out["voice_toward"] = r["voice_toward"]  # ADR-084: once its first evidence is reached
        other = [x for x in rows if x["period"] and (upto is None or at(x, "since_ordinal") <= hz)]
        if other:
            out["other_times"] = [f"〔{x['period']}〕{x['voice']}" for x in other]
        return out
    now = [r for r in rows if not r["period"]]
    begun = [r for r in now if upto is None or r["since_ordinal"] <= upto]
    r = begun[-1] if begun else (now[0] if now else rows[0])
    out = {"voice": r["voice"]}
    if upto is None or r["revealed_ordinal"] <= upto:
        out.update(personality=r["personality"], role=r["role"])
    if r["voice_toward"] and (upto is None or (r["toward_revealed_ordinal"] or 0) <= upto):
        out["voice_toward"] = r["voice_toward"]  # ADR-084: once its first evidence is reached
    other = [x for x in rows if x["period"] and (upto is None or x["since_ordinal"] <= upto)]
    if other:
        out["other_times"] = [f"〔{x['period']}〕{x['voice']}" for x in other]
    return out


def pair_relations(conn: sqlite3.Connection, book_id: str, a: str, b: str, names: dict[str, str],
                   at: int | None = None) -> list[str]:
    """How two people are related, as read (「羅蘭是艾登的祖父」), for tasks that render how one addresses the other.
    ``at``: as of that paragraph (begun by then and not yet replaced); None: the relations in force now."""
    from .visibility import visible_relations

    out = []
    for r in visible_relations(conn, book_id, at):
        if not ((r["a_id"] == a and r["b_id"] == b) or (r["a_id"] == b and r["b_id"] == a)):
            continue
        for x, y, role in ((r["a_id"], r["b_id"], r["a_is"]), (r["b_id"], r["a_id"], r["b_is"])):
            if role:
                out.append(f"{names.get(x, '?')}是{names.get(y, '?')}的{role}{relation_guess(r)}")
        if not (r["a_is"] or r["b_is"]):
            out.append(f"{names.get(r['a_id'], '?')}與{names.get(r['b_id'], '?')}：{r['relation_zh']}{relation_guess(r)}")
    return list(dict.fromkeys(out))[:4]


LINE_PAIRS = 3  # pairs of speaker and listener per paragraph whose relation is given


def line_relations(conn: sqlite3.Connection, book_id: str, unit_id: str, at: int, names: dict[str, str]) -> list[str]:
    """How the speaker and the listener of each line of the paragraph are related as of ``at`` (at most
    ``LINE_PAIRS`` pairs), named by ``names`` (a pair with someone not named there is left out): for a step judging
    你／您, honorifics and forms of address. Only those two; nothing about anyone else in the scene."""
    pairs: list[tuple[str, str]] = []
    for u in conn.execute("SELECT speaker_id_nullable sp, addressee_ids_json to_ FROM utterances WHERE unit_id=? "
                          "ORDER BY quote_index", (unit_id,)):
        for x in json.loads(u["to_"] or "[]"):
            if u["sp"] and x != u["sp"] and u["sp"] in names and x in names and \
                    (u["sp"], x) not in pairs and (x, u["sp"]) not in pairs:
                pairs.append((u["sp"], x))
    out: list[str] = []
    for a, b in pairs[:LINE_PAIRS]:
        out += pair_relations(conn, book_id, a, b, names, at=at)
    return list(dict.fromkeys(out))


def _merge_address(conn: sqlite3.Connection, keep_id: str, drop_id: str) -> None:
    """Address terms of a merged character: moved, or folded into the same speaker/addressee/form row."""
    for col in ("speaker_id", "addressee_id"):
        for r in conn.execute(f"SELECT * FROM address_terms WHERE {col}=?", (drop_id,)).fetchall():
            sp = keep_id if r["speaker_id"] == drop_id else r["speaker_id"]
            ad = keep_id if r["addressee_id"] == drop_id else r["addressee_id"]
            twin = conn.execute("SELECT * FROM address_terms WHERE speaker_id=? AND addressee_id=? AND form_ja=? AND id!=?",
                                (sp, ad, r["form_ja"], r["id"])).fetchone()
            if twin is None:
                conn.execute("UPDATE address_terms SET speaker_id=?, addressee_id=? WHERE id=?", (sp, ad, r["id"]))
                continue
            conn.execute("UPDATE OR IGNORE address_observations SET address_id=? WHERE address_id=?", (twin["id"], r["id"]))
            conn.execute("DELETE FROM address_observations WHERE address_id=?", (r["id"],))
            conn.execute("UPDATE address_terms SET uses=uses+?, form_zh=COALESCE(form_zh, ?) WHERE id=?",
                         (r["uses"], r["form_zh"], twin["id"]))
            conn.execute("UPDATE naming_proposals SET status='superseded' WHERE kind='address' AND ref=?", (str(r["id"]),))
            conn.execute("DELETE FROM address_terms WHERE id=?", (r["id"],))
