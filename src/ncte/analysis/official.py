"""Official Chinese edition alignment, naming extraction and voice examples (ADR-116).

For a series whose earlier volumes already have an official Traditional Chinese edition:
1. Import the Japanese EPUB and run ``ncte translate BOOK --mode context --read-only`` to build series memory.
2. Import and align the official Chinese EPUB (``ncte official import BOOK ZH.epub``) — deterministic paragraph DP
   alignment, plus representative official voice examples per character.
3. Extract official names, address terms and self-reference forms from aligned pairs (``ncte official extract BOOK``)
   with an LLM; the program verifies both Japanese and Chinese strings occur verbatim in the cited pair before saving
   them with ``origin='official'`` (priority: ``user`` > ``official`` > model).
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from ..config import Config
from ..epub.matter import story_hrefs
from ..epub.parser import load_epub, sha256_file
from ..epub.reassemble import extract_all_units
from ..epub.units import PH_RE, match_text
from ..errors import LLMError, NCTEError
from ..library import Book
from ..llm.base import LLMClient, StructuredMode
from ..llm.prompt_loader import load_prompt
from ..llm.schemas import OfficialExtractOutput
from ..memory import address as addr_mod
from ..memory.db import Transaction, utcnow
from ..memory.repository import FINDABLE, set_official_glossary
from ..qa.rules import term_in_text
from ..qa.typeset import halfwidth
from ..series import SERIES_SCOPE
from .split_read import call_in_parts

_QUOTE_OPEN = ("「", "『", "“", '"')
_KANJI_RE = re.compile(r"[\u4e00-\u9fff]")
_QUOTE_RE = re.compile(r"「(?:[^「」]|「[^「」]*」)*」|“[^”]*”")  # a spoken line, with a quote inside it
_ANCHOR_RE = re.compile(r"[0-9A-Za-z]+")
ALIGN_MIN_SCORE = 0.45
GAP_PENALTY = 0.38
# the share of aligned paragraphs that fit well (0.75 and up): 69–78% for a book beside its own translation, at most 27%
# beside another part of the story or another book (six books, 2026-12-23)
FITS_WELL, SAME_VOLUME_SHARE = 0.75, 0.5


@dataclass(frozen=True)
class AlignUnit:
    unit_id: str
    ordinal: int
    kind: str
    href: str
    text: str


@dataclass(frozen=True)
class AlignedPair:
    ja: AlignUnit
    zh: AlignUnit
    score: float


def _vis(text: str) -> str:
    return "".join(ch for ch in PH_RE.sub("", text) if not ch.isspace() and ch != "　")


def _is_dialogue(text: str) -> bool:
    s = _vis(text)
    return bool(s) and s[0] in _QUOTE_OPEN


def pair_score(ja: AlignUnit, zh: AlignUnit, i: int, n: int, j: int, m: int) -> float:
    """Deterministic similarity score in [0, 1] for aligning one Japanese and one Chinese paragraph."""
    ja_m = match_text(ja.text)
    ja_v, zh_v = _vis(ja_m), _vis(zh.text)
    if not ja_v or not zh_v:
        return 0.0

    score = 0.25
    # 1. Heading vs body text
    if ja.kind == "heading" and zh.kind == "heading":
        score += 0.25
    elif (ja.kind == "heading") != (zh.kind == "heading"):
        score -= 0.35

    # 2. Dialogue vs narration
    jd, zd = _is_dialogue(ja_m), _is_dialogue(zh.text)
    if jd and zd:
        score += 0.25
    elif not jd and not zd:
        score += 0.10
    else:
        score -= 0.30

    # 3. Length ratio (JA → zh-TW typically ~0.65–0.95)
    ratio = len(zh_v) / max(len(ja_v), 1)
    score += 0.30 * max(0.0, 1.0 - abs(ratio - 0.78) / 0.85)

    # 4. Anchor overlap (digits, Latin tokens, shared CJK kanji)
    ja_anc = set(_ANCHOR_RE.findall(halfwidth(ja_v).lower()))
    zh_anc = set(_ANCHOR_RE.findall(halfwidth(zh_v).lower()))
    if ja_anc and zh_anc:
        overlap = len(ja_anc & zh_anc) / max(len(ja_anc), len(zh_anc))
        score += 0.20 * overlap
    ja_k = set(_KANJI_RE.findall(ja_v))
    zh_k = set(_KANJI_RE.findall(zh_v))
    if ja_k and zh_k:
        score += 0.15 * (len(ja_k & zh_k) / max(min(len(ja_k), len(zh_k)), 1))

    # 5. Relative position guide
    pos_diff = abs(i / max(n, 1) - j / max(m, 1))
    if pos_diff <= 0.08:
        score += 0.08 * (1.0 - pos_diff / 0.08)
    elif pos_diff > 0.25:
        score -= min(0.20, (pos_diff - 0.25) * 0.5)

    return max(0.0, min(1.0, score))


def align_paragraphs(ja_units: list[AlignUnit], zh_units: list[AlignUnit], *,
                     min_score: float = ALIGN_MIN_SCORE) -> list[AlignedPair]:
    """Banded Needleman-Wunsch dynamic programming alignment between JA and ZH story paragraphs."""
    n, m = len(ja_units), len(zh_units)
    if not n or not m:
        return []
    band = max(32, abs(n - m) + 24)
    neg_inf = -1e9
    dp: dict[tuple[int, int], float] = {(0, 0): 0.0}
    back: dict[tuple[int, int], int] = {}  # 0=diag, 1=skip ja, 2=skip zh

    for i in range(n + 1):
        center = int(round(i * m / n)) if n else 0
        lo = max(0, center - band)
        hi = min(m, center + band)
        for j in range(lo, hi + 1):
            if i == 0 and j == 0:
                continue
            best = neg_inf
            move = -1
            if i > 0 and j > 0 and (i - 1, j - 1) in dp:
                sc = pair_score(ja_units[i - 1], zh_units[j - 1], i - 1, n, j - 1, m)
                cand = dp[(i - 1, j - 1)] + sc
                if cand > best:
                    best, move = cand, 0
            if i > 0 and (i - 1, j) in dp:
                cand = dp[(i - 1, j)] - GAP_PENALTY
                if cand > best:
                    best, move = cand, 1
            if j > 0 and (i, j - 1) in dp:
                cand = dp[(i, j - 1)] - GAP_PENALTY
                if cand > best:
                    best, move = cand, 2
            if move >= 0:
                dp[(i, j)] = best
                back[(i, j)] = move

    pairs: list[AlignedPair] = []
    i, j = n, m
    while i > 0 or j > 0:
        move = back.get((i, j), -1)
        if move == 0:
            sc = pair_score(ja_units[i - 1], zh_units[j - 1], i - 1, n, j - 1, m)
            if sc >= min_score:
                pairs.append(AlignedPair(ja=ja_units[i - 1], zh=zh_units[j - 1], score=round(sc, 4)))
            i -= 1
            j -= 1
        elif move == 1:
            i -= 1
        elif move == 2:
            j -= 1
        else:
            break
    pairs.reverse()
    return pairs


def _ja_story_units(conn: sqlite3.Connection, book_id: str) -> list[AlignUnit]:
    story = story_hrefs(conn, book_id)
    rows = conn.execute(
        "SELECT id, ordinal, kind, resource_href, plain_text FROM units WHERE book_id=? AND translatable=1 "
        "AND kind IN ('text','heading') AND spine_index IS NOT NULL AND is_separator=0 ORDER BY ordinal",
        (book_id,),
    ).fetchall()
    filtered = [r for r in rows if r["resource_href"] in story] or rows
    return [AlignUnit(r["id"], int(r["ordinal"]), r["kind"], r["resource_href"], r["plain_text"]) for r in filtered]


def _zh_story_units(zh_epub: Path) -> tuple[str, str, list[AlignUnit]]:
    pkg = load_epub(zh_epub)
    digest = sha256_file(zh_epub)
    extracted = extract_all_units(pkg)
    body = [(idx, u) for idx, (spine, u) in enumerate(extracted)
            if spine is not None and u.translatable and u.kind in ("text", "heading") and not u.is_separator]
    units = [AlignUnit(f"zh_{idx}", idx, u.kind, u.resource_href, u.plain_text) for idx, u in body]
    return pkg.title or zh_epub.stem, digest, units


def align_official_epub(conn: sqlite3.Connection, book_id: str, zh_epub: str | Path) -> dict[str, Any]:
    """Safely parse and align an official Chinese EPUB against an already-imported Japanese book."""
    path = Path(zh_epub).expanduser().resolve()
    title, digest, zh_units = _zh_story_units(path)
    ja_units = _ja_story_units(conn, book_id)
    pairs = align_paragraphs(ja_units, zh_units)
    with Transaction(conn):
        conn.execute("DELETE FROM official_alignments WHERE book_id=?", (book_id,))
        conn.execute("DELETE FROM official_editions WHERE book_id=?", (book_id,))
        conn.execute(
            "INSERT INTO official_editions(book_id, source_path, sha256, title, aligned_count, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (book_id, str(path), digest, title, len(pairs), utcnow()),
        )
        conn.executemany(
            "INSERT INTO official_alignments(book_id, unit_id, ordinal, zh_text, zh_href, zh_index, score) "
            "VALUES (?,?,?,?,?,?,?)",
            [(book_id, p.ja.unit_id, p.ja.ordinal, p.zh.text, p.zh.href, p.zh.ordinal, p.score) for p in pairs],
        )
        voices = refresh_official_voice_examples(conn, book_id)
    return {
        "book_id": book_id,
        "doubtful": bool(pairs) and sum(p.score >= FITS_WELL for p in pairs) < SAME_VOLUME_SHARE * len(pairs),
        "official_title": title,
        "ja_units": len(ja_units),
        "zh_units": len(zh_units),
        "aligned": len(pairs),
        "voice_examples": voices,
    }


def refresh_official_voice_examples(conn: sqlite3.Connection, book_id: str, *, max_per_character: int = 5) -> int:
    """Populate representative official dialogue lines per character from ``utterances`` × ``official_alignments``."""
    conn.execute("DELETE FROM official_voice_examples WHERE book_id=?", (book_id,))
    rows = conn.execute(
        "SELECT ut.speaker_id_nullable AS cid, ut.unit_id, u.ordinal, ut.quote_text, ut.quote_index, ut.status, "
        "(SELECT COUNT(*) FROM utterances x WHERE x.unit_id=ut.unit_id) AS quotes, oa.zh_text, oa.score "
        "FROM utterances ut "
        "JOIN units u ON u.id=ut.unit_id "
        "JOIN official_alignments oa ON oa.book_id=ut.book_id AND oa.unit_id=ut.unit_id "
        "WHERE ut.book_id=? AND ut.speaker_id_nullable IS NOT NULL "
        "AND ut.status IN ('explicit','human_verified','inferred') "
        "ORDER BY u.ordinal, ut.quote_index",
        (book_id,),
    ).fetchall()
    by_char: dict[str, list[sqlite3.Row]] = {}
    lines: dict[tuple[str, int], str] = {}
    for r in rows:
        # the character's own line: in a paragraph with someone else's, or with narration, the Chinese one at the same
        # place — when both sides have as many; else which is whose cannot be told and the paragraph gives no example
        zh = _QUOTE_RE.findall(PH_RE.sub("", r["zh_text"]))
        if len(zh) != r["quotes"] or not 0 <= r["quote_index"] < len(zh):
            continue
        lines[(r["unit_id"], r["quote_index"])] = zh[r["quote_index"]]
        by_char.setdefault(str(r["cid"]), []).append(r)

    inserted = 0
    now = utcnow()
    for cid, items in by_char.items():
        # Prefer explicit/human_verified substantive quotes; fall back to inferred if none
        strong = [r for r in items if r["status"] in ("explicit", "human_verified")]
        pool = strong or items
        substantive = [r for r in pool if len(_vis(match_text(r["quote_text"]))) >= 6]
        cand = substantive or pool
        # Deduplicate by unit_id while keeping ordinal order
        seen_u: set[str] = set()
        uniq = []
        for r in cand:
            if r["unit_id"] not in seen_u:
                seen_u.add(r["unit_id"])
                uniq.append(r)
        if len(uniq) > max_per_character:
            uniq = [uniq[i * (len(uniq) - 1) // (max_per_character - 1)] for i in range(max_per_character)]
        for r in uniq:
            cur = conn.execute(
                "INSERT OR IGNORE INTO official_voice_examples"
                "(book_id, character_id, unit_id, ordinal, ja_text, zh_text, created_at) VALUES (?,?,?,?,?,?,?)",
                (book_id, cid, r["unit_id"], int(r["ordinal"]), match_text(r["quote_text"]),
                 lines[(r["unit_id"], r["quote_index"])], now),
            )
            inserted += cur.rowcount
    return inserted


def _char_lookup(conn: sqlite3.Connection, book_id: str) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Return (character list for prompt, ref -> character_id lookup covering id, canonical_name, unique aliases)."""
    rows = conn.execute(
        f"SELECT id, canonical_name, display_name_zh, aliases_json FROM characters WHERE {SERIES_SCOPE} AND {FINDABLE} "
        "ORDER BY known_from_ordinal",
        (book_id,),
    ).fetchall()
    chars: list[dict[str, Any]] = []
    lookup: dict[str, str] = {}
    alias_owners: dict[str, set[str]] = {}
    for r in rows:
        aliases = json.loads(r["aliases_json"] or "[]")
        chars.append({"id": r["id"], "name_ja": r["canonical_name"], "name_zh": r["display_name_zh"], "aliases": aliases})
        lookup[r["id"]] = r["id"]
        lookup[r["canonical_name"]] = r["id"]
        for a in aliases:
            alias_owners.setdefault(a, set()).add(r["id"])
    for a, owners in alias_owners.items():
        if len(owners) == 1 and a not in lookup:
            lookup[a] = next(iter(owners))
    return chars, lookup


def _times(conn: sqlite3.Connection, book_id: str, ja: str, zh: str) -> int:
    """In how many aligned paragraphs of the series the two are found together."""
    zh_h = halfwidth(zh)
    return sum(zh_h in halfwidth(r[1]) and (term_in_text(ja, m) or ja in m) for r in conn.execute(
        f"SELECT u.plain_text, oa.zh_text FROM official_alignments oa JOIN units u ON u.id=oa.unit_id WHERE oa.{SERIES_SCOPE} "
        "AND instr(oa.zh_text, ?) > 0", (book_id, zh)) if (m := match_text(r[0])))


def apply_official_extract(conn: sqlite3.Connection, book_id: str, out: OfficialExtractOutput,
                           pair_map: dict[str, tuple[int, str, str]], *,
                           edition_title: str = "") -> dict[str, int]:
    """Validate every extracted item verbatim against its cited aligned pair and persist with ``origin='official'``."""
    _, lookup = _char_lookup(conn, book_id)
    stats = {"names_applied": 0, "names_rejected": 0, "address_applied": 0, "address_rejected": 0}
    default_note = f"官方中文版（{edition_title}）" if edition_title else "官方中文版"

    for item in out.names:
        ja, zh = item.ja.strip(), item.zh.strip()
        pair = pair_map.get(item.unit_id)
        if not ja or not zh or pair is None:
            stats["names_rejected"] += 1
            continue
        _ord, ja_text, zh_text = pair
        ja_m = match_text(ja_text)
        if not (term_in_text(ja, ja_m) or ja in ja_m) or halfwidth(zh) not in halfwidth(zh_text):
            stats["names_rejected"] += 1
            continue
        note = item.note.strip() or default_note
        now = conn.execute(f"SELECT target_term FROM glossary WHERE {SERIES_SCOPE} AND source_term=? AND origin='official'",
                           (book_id, ja)).fetchone()
        if now is not None and now[0] != zh and _times(conn, book_id, ja, zh) <= _times(conn, book_id, ja, now[0]):
            continue  # one paragraph's nickname (or a paragraph set beside the wrong one) does not replace the name
        if set_official_glossary(conn, book_id, ja, zh, category=item.category,
                                 first_unit_id=item.unit_id, note=note):
            stats["names_applied"] += 1

    for a in out.address:
        fja, fzh = a.form_ja.strip(), a.form_zh.strip()
        pair = pair_map.get(a.unit_id)
        sp_id = lookup.get(a.speaker_ref.strip())
        ad_id = sp_id if a.is_self else (lookup.get((a.addressee_ref or "").strip()) if a.addressee_ref else None)
        if not fja or not fzh or pair is None or not sp_id or not ad_id:
            stats["address_rejected"] += 1
            continue
        ordinal, ja_text, zh_text = pair
        ja_m = match_text(ja_text)
        if fja not in ja_m or halfwidth(fzh) not in halfwidth(zh_text):
            stats["address_rejected"] += 1
            continue
        addr_mod.upsert(conn, book_id, sp_id, ad_id, fja, ordinal=ordinal, unit_id=a.unit_id,
                        origin="official", certainty="explicit", form_zh=fzh, quote=ja_m[:200],
                        note=a.note.strip() or default_note)
        stats["address_applied"] += 1

    return stats


def _asked_before_stopping(conn: sqlite3.Connection, book_id: str, since: str) -> set[str]:
    """The paragraphs already asked, when the last time was stopped part way (those since the last one that finished,
    for this alignment); empty when it finished: asked again, the whole book is meant."""
    done: set[str] = set()
    for run_id, status in conn.execute(
            "SELECT id, status FROM runs r WHERE book_id=? AND started_at>=? AND EXISTS (SELECT 1 FROM llm_requests q "
            "WHERE q.run_id=r.id AND q.stage='official_extract') ORDER BY started_at DESC, rowid DESC", (book_id, since)):
        if status == "completed":
            break
        for (ids,) in conn.execute("SELECT unit_ids_json FROM llm_requests WHERE run_id=? AND stage='official_extract' "
                                   "AND status='succeeded'", (run_id,)):
            done.update(json.loads(ids or "[]"))
    return done


def extract_official_naming(conn: sqlite3.Connection, cfg: Config, book: Book, client: LLMClient, *,
                            model: str | None = None, budget_usd: float = 2.0, chunk_size: int = 50,
                            log: Any = print, progress: Any = None, stop: Any = None) -> dict[str, int]:
    """Ask the LLM to extract official names, address terms and self-reference forms from aligned JA/ZH pairs.
    ``progress(done, total)`` is told after each request; ``stop()`` returning true, or the budget, ends it before the
    next one, with what was found so far kept (``chunks_left`` says how many were not asked). Asked again after that,
    it goes on with the paragraphs not asked yet."""
    import threading

    from ..llm.base import MODEL_PARAMS
    from ..translation.orchestrator import DbRecorder, RunOptions, create_run, resolve_pricing, run_spent
    from ..translation.translator import call_structured

    ed = conn.execute("SELECT * FROM official_editions WHERE book_id=?", (book.id,)).fetchone()
    if ed is None:
        raise NCTEError("no official Chinese edition aligned for this book; run `ncte official import` first")
    rows = conn.execute(
        "SELECT oa.unit_id, oa.ordinal, u.plain_text AS ja_text, oa.zh_text "
        "FROM official_alignments oa JOIN units u ON u.id=oa.unit_id "
        "WHERE oa.book_id=? ORDER BY oa.ordinal",
        (book.id,),
    ).fetchall()
    if not rows:
        raise NCTEError("official_alignments is empty for this book")

    asked = _asked_before_stopping(conn, book.id, ed["created_at"])
    rows = [r for r in rows if r["unit_id"] not in asked]
    use_model = model or cfg.openrouter.model
    pricing, _ = resolve_pricing(conn, client, use_model, log=log)
    MODEL_PARAMS[use_model] = set(pricing.supported_parameters)
    prompt = load_prompt("official_extract")
    chars, _ = _char_lookup(conn, book.id)

    opts = RunOptions(mode="official_extract", model=use_model, budget_usd=budget_usd,
                      client="fake" if client.name == "fake" else cfg.openrouter.provider, read_only=True)
    run_id = create_run(conn, cfg, book, opts)
    recorder = DbRecorder(conn, threading.RLock(), run_id, book.id, pricing, reuse=False)

    # Utterance speaker hints per unit
    utts: dict[str, list[dict[str, Any]]] = {}
    for u in conn.execute(
        "SELECT unit_id, speaker_id_nullable, addressee_ids_json FROM utterances WHERE book_id=? "
        "AND speaker_id_nullable IS NOT NULL", (book.id,),
    ):
        utts.setdefault(u["unit_id"], []).append({
            "speaker_id": u["speaker_id_nullable"],
            "addressee_ids": json.loads(u["addressee_ids_json"] or "[]"),
        })

    totals = {"chunks": 0, "names_applied": 0, "names_rejected": 0, "address_applied": 0,
              "address_rejected": 0, "voice_examples": 0, "chunks_left": 0}
    mode: StructuredMode = cast(StructuredMode, pricing.structured_mode)
    starts = range(0, len(rows), max(1, chunk_size))

    def ask(part: dict[str, Any]) -> Any:
        nonlocal mode
        out, _, mode = call_structured(client, recorder, stage="official_extract", model=use_model, prompt=prompt,
                                       payload=part, mode=mode, cfg=cfg, est_cost=0.0,
                                       unit_ids=[p["unit_id"] for p in part["pairs"]])
        return out

    refused: list[str] = []  # paragraphs the content filter does not let through
    in_a_row = 0
    status = "interrupted"  # until it has asked everything: also when a request fails, and the next time goes on
    with Transaction(conn):
        conn.execute("UPDATE runs SET status=? WHERE id=?", (status, run_id))
    for n_done, start in enumerate(starts):
        if progress is not None:
            progress(n_done, len(starts))
        if stop is not None and stop():
            totals["chunks_left"] += len(starts) - n_done
            break
        spent, _ = run_spent(conn, run_id)
        if spent >= budget_usd:
            log(f"official extract stopped at budget ${budget_usd:.2f}")
            totals["chunks_left"] += len(starts) - n_done
            status = "budget_exhausted"
            break
        chunk = rows[start:start + chunk_size]
        pair_map = {r["unit_id"]: (int(r["ordinal"]), r["ja_text"], r["zh_text"]) for r in chunk}
        payload = {
            "task": "official_extract",
            "characters": chars,
            "pairs": [
                {
                    "unit_id": r["unit_id"],
                    "ja": match_text(r["ja_text"]),
                    "zh": r["zh_text"],
                    **({"utterances": utts[r["unit_id"]]} if r["unit_id"] in utts else {}),
                }
                for r in chunk
            ],
        }
        failed: list[tuple[dict[str, Any], LLMError]] = []
        # refused by the content filter: asked in halves, and what is still refused is left out for good; a request that
        # failed otherwise is asked the next time, and two such in a row end this one
        parsed = call_in_parts(ask, payload, "pairs", refused, failures=failed)
        in_a_row = in_a_row + 1 if failed else 0
        if failed:
            totals["chunks_left"] += 1
            log(f"official extract: a request failed and is asked the next time: {str(failed[-1][1])[:200]}")
            if in_a_row >= 2:
                raise failed[-1][1]
        if parsed is None:
            continue
        assert isinstance(parsed, OfficialExtractOutput)
        with Transaction(conn):
            got = apply_official_extract(conn, book.id, parsed, pair_map, edition_title=ed["title"] or "")
        totals["chunks"] += 1
        for k, v in got.items():
            totals[k] += v

    with Transaction(conn):
        totals["voice_examples"] = refresh_official_voice_examples(conn, book.id)
        totals["refused"] = len(refused)
        conn.execute("UPDATE runs SET status=?, finished_at=? WHERE id=?",
                     (status if totals["chunks_left"] else "completed", utcnow(), run_id))
    if progress is not None and not totals["chunks_left"]:
        progress(len(starts), len(starts))
    return totals


def official_status(conn: sqlite3.Connection, book_id: str) -> dict[str, Any]:
    ed = conn.execute("SELECT * FROM official_editions WHERE book_id=?", (book_id,)).fetchone()
    n_glossary = conn.execute(
        f"SELECT COUNT(*) FROM glossary WHERE {SERIES_SCOPE} AND origin='official'", (book_id,),
    ).fetchone()[0]
    n_addr = conn.execute(
        "SELECT COUNT(*) FROM address_terms WHERE book_id=? AND zh_origin='official'", (book_id,),
    ).fetchone()[0]
    n_voice = conn.execute(
        "SELECT COUNT(*) FROM official_voice_examples WHERE book_id=?", (book_id,),
    ).fetchone()[0]
    fits = conn.execute("SELECT AVG(score>=?) FROM official_alignments WHERE book_id=?", (FITS_WELL, book_id)).fetchone()[0]
    return {
        "aligned": ed is not None,
        "doubtful": fits is not None and fits < SAME_VOLUME_SHARE,  # maybe not the same volume: said on the page
        "official_title": ed["title"] if ed else None,
        "aligned_units": int(ed["aligned_count"]) if ed else 0,
        "official_glossary": int(n_glossary),
        "official_address": int(n_addr),
        "voice_examples": int(n_voice),
    }
