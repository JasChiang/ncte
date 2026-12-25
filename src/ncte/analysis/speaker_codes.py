"""A line whose own reason names someone other than the person it was given to (ADR-127).

The reading answers with short codes (``C7``) and says in a few words why (「瑪格從旁飛撲過來」). In a request with many
people a code can be the wrong one while the reason is right, and then every line of that person in the scene, who
the others speak to and who is present all carry it. The program compares the two — whether the name in the reason
is one of the chosen card's — and never decides who speaks: such a line goes to the second look with the person the
reason names among the candidates (the scene's own list has only the wrong one). Where the second look then gave a
line to the person named, the lines of that scene said to the wrong one are asked too: to whom they are said.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..memory.repository import placeholder_name
from ..series import SERIES_SCOPE

MIN_NAME = 2  # one character (「雷」) is in too many words to be looked for in a sentence
NARRATOR = "敘述者"  # what the reading's prompts call the first-person narrator


def card_names(conn: sqlite3.Connection, book_id: str) -> dict[str, set[str]]:
    """Card → every name a reason may use for it: Japanese and, by the term list, Chinese."""
    zh = {r[0]: r[1] for r in conn.execute(f"SELECT source_term, target_term FROM glossary WHERE {SERIES_SCOPE}",
                                           (book_id,))}
    out = {}
    for c in conn.execute(f"SELECT * FROM characters WHERE {SERIES_SCOPE}", (book_id,)):
        ja = [c["canonical_name"], *json.loads(c["aliases_json"] or "[]")]
        out[c["id"]] = {n for n in [*ja, c["display_name_zh"], *(zh.get(x) for x in ja)]
                        if n and len(n) >= MIN_NAME and not placeholder_name(n)}
    return out


def named_instead(note: str, chosen: str, listeners: set[str], names: dict[str, set[str]]) -> set[str]:
    """The people ``note`` names when it does not name ``chosen``: none when it does, or when all it names are the
    people the line is said to. A name that is part of one of ``chosen``'s own (or theirs) says nothing."""
    own = names.get(chosen, set())
    if any(n in note for n in own):
        return set()
    known = own | {n for x in listeners for n in names.get(x, set())}
    return {cid for cid, ns in names.items() if cid != chosen and cid not in listeners
            and any(n in note and not any(n in k for k in known) for n in ns)}


def _narrators(conn: sqlite3.Connection, book_id: str) -> dict[str, str]:
    """Scene → the card of its first-person narrator."""
    out = {}
    for sid, state in conn.execute("SELECT id, state_json FROM scenes WHERE book_id=?", (book_id,)):
        narr = json.loads(state or "{}").get("narration") or {}
        if narr.get("narrator"):
            out[sid] = narr["narrator"]
    return out


def contradicted(conn: sqlite3.Connection, book_id: str) -> dict[str, set[str]]:
    """Line → the people its reason names instead of the person the reading gave it to (as first read, whatever a
    later look made of it)."""
    names, narrators = card_names(conn, book_id), _narrators(conn, book_id)
    out = {}
    for r in conn.execute("SELECT u.id, u.scene_id, u.addressee_ids_json, h.candidate_character_id c, h.evidence_json e "
                          "FROM speaker_hypotheses h JOIN utterances u ON u.id=h.utterance_id WHERE u.book_id=? AND "
                          "h.status='selected' AND h.source='llm' AND u.status!='human_verified'", (book_id,)):
        note = str(json.loads(r["e"] or "{}").get("note") or "")
        if not note or r["c"] not in names or (NARRATOR in note and narrators.get(r["scene_id"]) == r["c"]):
            continue
        if others := named_instead(note, r["c"], set(json.loads(r["addressee_ids_json"] or "[]")), names):
            out[r["id"]] = others
    return out


def wrong_codes(conn: sqlite3.Connection, book_id: str) -> dict[tuple[str, str], set[str]]:
    """(scene, the card the reading gave) → the people the second look found there instead, as the reasons had said."""
    named = contradicted(conn, book_id)
    out: dict[tuple[str, str], set[str]] = {}
    for r in conn.execute("SELECT u.id, u.scene_id, u.speaker_id_nullable s, h.candidate_character_id c FROM "
                          "speaker_hypotheses h JOIN utterances u ON u.id=h.utterance_id WHERE u.book_id=? AND "
                          "h.status='selected' AND h.source='llm'", (book_id,)):
        if r["s"] != r["c"] and r["s"] in named.get(r["id"], set()):
            out.setdefault((r["scene_id"], r["c"]), set()).add(r["s"])
    return out


def said_to(conn: sqlite3.Connection, book_id: str) -> list[tuple[sqlite3.Row, set[str]]]:
    """The lines (with their ``ordinal``) recorded as said to a card that was the wrong code in their scene, each with
    the people found there instead."""
    wrong = wrong_codes(conn, book_id)
    out = []
    for u in conn.execute("SELECT ut.*, un.ordinal FROM utterances ut JOIN units un ON un.id=ut.unit_id WHERE ut.book_id=? "
                          "AND ut.status!='human_verified' ORDER BY un.ordinal, ut.quote_index", (book_id,)):
        if found := {x for to in json.loads(u["addressee_ids_json"] or "[]") for x in wrong.get((u["scene_id"], to), ())}:
            out.append((u, found))
    return out


def _swap(value: Any, old: str, new: str) -> Any:
    """``value`` with the card ``old`` replaced by ``new`` wherever it stands alone, in lists and objects."""
    if isinstance(value, dict):
        return {k: _swap(v, old, new) for k, v in value.items()}
    if isinstance(value, list):
        swapped = [_swap(v, old, new) for v in value]
        return list(dict.fromkeys(swapped)) if all(isinstance(v, str) for v in swapped) else swapped
    return new if value == old else value


def _once(people: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each person present once, with all the paragraphs that show it."""
    out: dict[str, dict[str, Any]] = {}
    for p in people:
        have = out.setdefault(p["character_id"], {**p, "evidence_unit_ids": []})
        have["evidence_unit_ids"] = list(dict.fromkeys([*have["evidence_unit_ids"], *(p.get("evidence_unit_ids") or [])]))
    return list(out.values())


def follow(conn: sqlite3.Connection, book_id: str) -> int:
    """A wrong code left with no line of its own in the scene, said by it or to it, is not kept among those present and
    acting either: the person found takes its place (when it was one person). Returns the scenes changed."""
    done = 0
    for (scene, old), found in wrong_codes(conn, book_id).items():
        here = conn.execute("SELECT speaker_id_nullable, addressee_ids_json FROM utterances WHERE book_id=? AND scene_id=?",
                            (book_id, scene)).fetchall()
        if len(found) != 1 or any(u[0] == old or old in json.loads(u[1] or "[]") for u in here):
            continue
        state = json.loads(conn.execute("SELECT state_json FROM scenes WHERE book_id=? AND id=?",
                                        (book_id, scene)).fetchone()[0] or "{}")
        after = {**state, **{k: _swap(state[k], old, next(iter(found))) for k in
                             ("participants", "actions", "props", "situation") if state.get(k)}}
        if after == state:
            continue
        if after.get("participants"):
            after["participants"] = _once(after["participants"])
        conn.execute("UPDATE scenes SET state_json=? WHERE book_id=? AND id=?",
                     (json.dumps(after, ensure_ascii=False), book_id, scene))
        done += 1
    return done
