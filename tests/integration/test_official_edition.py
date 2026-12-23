"""ADR-116: read-only series memory building, official Chinese edition alignment, naming extraction & voice examples."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from ncte.analysis.naming import build_naming_payload, decide
from ncte.analysis.official import (
    align_official_epub,
    extract_official_naming,
    official_status,
    refresh_official_voice_examples,
)
from ncte.config import Config
from ncte.errors import ContentBlockedError, RequestRejectedError
from ncte.llm.fake import FakeLLM, default_scene_analyze
from ncte.memory.db import Transaction, utcnow
from ncte.memory.repository import set_glossary, set_official_glossary
from ncte.memory.retrieval import memory_context
from ncte.translation.context_pipeline import ContextOrchestrator
from ncte.translation.orchestrator import RunOptions, create_run
from ncte.workspace import Workspace, move_book


def _make_epub(path: Path, title: str, chapters: list[tuple[str, list[str]]], lang: str = "ja") -> Path:
    items, spine, nav = [], [], []
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" '
                    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
                    '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
                    '</rootfiles></container>')
        for i, (ch_title, paras) in enumerate(chapters, 1):
            href = f"ch{i}.xhtml"
            body = f"<h1>{ch_title}</h1>" + "".join(f"<p>{p}</p>" for p in paras)
            zf.writestr(f"OEBPS/{href}", f'<?xml version="1.0" encoding="utf-8"?>'
                        f'<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="{lang}">'
                        f'<head><title>{ch_title}</title></head><body>{body}</body></html>')
            items.append(f'<item id="ch{i}" href="{href}" media-type="application/xhtml+xml"/>')
            spine.append(f'<itemref idref="ch{i}"/>')
            nav.append(f'<li><a href="{href}">{ch_title}</a></li>')
        zf.writestr("OEBPS/nav.xhtml", f'<?xml version="1.0" encoding="utf-8"?>'
                    f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
                    f'<head><title>目次</title></head><body><nav epub:type="toc"><ol>{"".join(nav)}</ol></nav></body></html>')
        zf.writestr("OEBPS/content.opf", f'<?xml version="1.0" encoding="utf-8"?>'
                    f'<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
                    f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                    f'<dc:identifier id="id">{title}</dc:identifier><dc:title>{title}</dc:title>'
                    f'<dc:language>{lang}</dc:language></metadata><manifest>'
                    f'<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
                    f'{"".join(items)}</manifest><spine>{"".join(spine)}</spine></package>')
    return path


def _sample_books(tmp_path: Path) -> tuple[Path, Path, Path]:
    ja_v1 = _make_epub(tmp_path / "v1_ja.epub", "星辰記 1", [
        ("第一章　王都アステリア", [
            "王都アステリアの鐘が鳴った。",
            "「カイト、準備はいいか？」とミナは微笑んで言った。",
            "「ああ、俺に任せろよ、ミナ姉さん」とカイトは答えた。",
            "二人はギルドの扉を押し開けた。",
        ]),
    ], lang="ja")
    zh_v1 = _make_epub(tmp_path / "v1_zh.epub", "星辰記 1 官方中文版", [
        ("第一章　王都艾斯特利亞", [
            "王都艾斯特利亞的鐘聲響起。",
            "「海斗，準備好了嗎？」美奈微笑著說道。",
            "「嗯，包在俺身上吧，美奈姊！」海斗回答道。",
            "（官方版附註：此處省略一段插圖說明）",
            "兩人推開了公會的大門。",
        ]),
    ], lang="zh-TW")
    ja_v2 = _make_epub(tmp_path / "v2_ja.epub", "星辰記 2", [
        ("第一章　旅立ち", [
            "「カイト、アステリアを出るよ」とミナは言った。",
            "「了解だ、ミナ姉さん」とカイトは頷いた。",
        ]),
    ], lang="ja")
    return ja_v1, zh_v1, ja_v2


def test_read_only_builds_memory_without_translating(tmp_path: Path):
    ja_v1, _, _ = _sample_books(tmp_path)
    cfg = Config()
    cfg.app.workspace = str(tmp_path / "ws")
    ws = Workspace(cfg)
    conn, book, _ = ws.import_book(ja_v1, series="星辰記", volume=1)

    llm = FakeLLM(models=[cfg.openrouter.model])
    opts = RunOptions(mode="context", model=cfg.openrouter.model, budget_usd=5.0, client="fake", read_only=True)
    rid = create_run(conn, cfg, book, opts)
    summary = ContextOrchestrator(conn, cfg, llm, book, rid, opts, log=lambda _: None).run()

    assert summary.status == "completed"
    # Zero translations created, but scenes & utterances were read and analyzed
    assert conn.execute("SELECT COUNT(*) FROM translations").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM scenes WHERE book_id=? AND version>0", (book.id,)).fetchone()[0] >= 1
    assert conn.execute("SELECT COUNT(*) FROM utterances WHERE book_id=?", (book.id,)).fetchone()[0] >= 2


def test_official_alignment_extraction_priority_and_voice_examples(tmp_path: Path):
    ja_v1, zh_v1, ja_v2 = _sample_books(tmp_path)
    cfg = Config()
    cfg.app.workspace = str(tmp_path / "ws")
    ws = Workspace(cfg)
    conn, v1, _ = ws.import_book(ja_v1, series="星辰記", volume=1)

    # First read volume 1 (read-only) so characters and explicit utterances exist
    def fake_analyze(payload, req):
        out = default_scene_analyze(payload, req)
        units = payload["units"]
        kaito_uid = next(u["unit_id"] for u in units if "カイト" in u.get("source", ""))
        mina_uid = next(u["unit_id"] for u in units if "ミナ" in u.get("source", ""))
        quotes = payload.get("quotes") or []
        utts = []
        for q in quotes:
            qtxt = q.get("text") or ""
            spk = "new_mina" if "準備はいいか" in qtxt else "new_kaito"
            to = ["new_kaito"] if spk == "new_mina" else ["new_mina"]
            tag = "とミナは微笑んで言った" if spk == "new_mina" else "とカイトは答えた"
            utts.append({
                "unit_id": q["unit_id"], "quote_index": q["quote_index"],
                "speaker_ref": spk,
                "speaker_candidates": [{"character_ref": spk, "evidence_types": ["dialogue_tag"],
                                        "evidence_unit_ids": [q["unit_id"]], "note": ""}],
                "listener_refs": to, "resolution_status": "explicit", "tag": tag, "contradictions": [],
            })
        out["new_characters"] = [
            {"temp_id": "new_kaito", "name_ja": "カイト", "aliases_ja": [], "proposed_name_zh": "凱特",
             "evidence_unit_ids": [kaito_uid]},
            {"temp_id": "new_mina", "name_ja": "ミナ", "aliases_ja": [], "proposed_name_zh": "米娜",
             "evidence_unit_ids": [mina_uid]},
        ]
        out["utterances"] = utts
        return out

    llm_read = FakeLLM(models=[cfg.openrouter.model], responders={"scene_analyze": fake_analyze})
    opts = RunOptions(mode="context", model=cfg.openrouter.model, budget_usd=5.0, client="fake", read_only=True)
    rid = create_run(conn, cfg, v1, opts)
    ContextOrchestrator(conn, cfg, llm_read, v1, rid, opts, log=lambda _: None).run()

    # Align official Chinese EPUB (even with an extra Chinese paragraph in the middle)
    aligned = align_official_epub(conn, v1.id, zh_v1)
    assert aligned["aligned"] == 5  # heading + 4 Japanese paragraphs all aligned despite extra ZH note
    assert aligned["voice_examples"] >= 2

    # Run LLM extraction with both valid grounded claims AND ungrounded hallucinations
    def fake_extract(payload, _req):
        pairs = payload["pairs"]
        def by_sub(sub: str) -> str:
            return next(p["unit_id"] for p in pairs if sub in p["ja"])
        return {
            "names": [
                {"ja": "アステリア", "zh": "艾斯特利亞", "category": "place", "unit_id": by_sub("アステリアの鐘")},
                {"ja": "カイト", "zh": "海斗", "category": "character", "unit_id": by_sub("準備はいいか")},
                {"ja": "ミナ", "zh": "美奈", "category": "character", "unit_id": by_sub("準備はいいか")},
                # Hallucinated ZH not in aligned pair → must be rejected
                {"ja": "ギルド", "zh": "冒險者聯盟", "category": "organization", "unit_id": by_sub("ギルドの扉")},
                # Hallucinated JA not in aligned pair → must be rejected
                {"ja": "魔王城", "zh": "公會", "category": "place", "unit_id": by_sub("ギルドの扉")},
            ],
            "address": [
                {"speaker_ref": "カイト", "addressee_ref": "ミナ", "form_ja": "ミナ姉さん", "form_zh": "美奈姊",
                 "is_self": False, "unit_id": by_sub("ミナ姉さん")},
                {"speaker_ref": "カイト", "form_ja": "俺", "form_zh": "俺",
                 "is_self": True, "unit_id": by_sub("俺に任せろ")},
                # Hallucinated address ZH → must be rejected
                {"speaker_ref": "ミナ", "addressee_ref": "カイト", "form_ja": "カイト", "form_zh": "凱特君",
                 "is_self": False, "unit_id": by_sub("準備はいいか")},
            ],
        }

    llm_ext = FakeLLM(models=[cfg.openrouter.model], responders={"official_extract": fake_extract})
    got = extract_official_naming(conn, cfg, v1, llm_ext, log=lambda _: None)
    assert got["names_applied"] == 3
    assert got["names_rejected"] == 2
    assert got["address_applied"] == 2
    assert got["address_rejected"] == 1

    # Verify official entries have origin='official', verified=1, and superseded model's 凱特/米娜
    gl = {r["source_term"]: (r["target_term"], r["origin"], r["verified"])
          for r in conn.execute("SELECT source_term, target_term, origin, verified FROM glossary WHERE book_id=?", (v1.id,))}
    assert gl["アステリア"] == ("艾斯特利亞", "official", 1)
    assert gl["カイト"] == ("海斗", "official", 1)
    assert gl["ミナ"] == ("美奈", "official", 1)
    assert "魔王城" not in gl

    # Naming payload must NOT re-propose official names or official address terms
    npl = build_naming_payload(conn, v1.id)
    assert not {n["ja"] for n in npl["names"]} & {"アステリア", "カイト", "ミナ"}
    assert not {a["ja"] for a in npl["address"]} & {"ミナ姉さん"}

    # Human decision still overrides official, and subsequent official extract cannot overwrite human
    with Transaction(conn):
        set_glossary(conn, v1.id, "カイト", "凱斗", category="character", verified=True)
    got2 = extract_official_naming(conn, cfg, v1, llm_ext, log=lambda _: None)
    assert conn.execute("SELECT target_term, origin FROM glossary WHERE book_id=? AND source_term='カイト'",
                        (v1.id,)).fetchone()[:2] == ("凱斗", "user")
    assert got2["names_applied"] == 2  # アステリア & ミナ updated, カイト protected by user origin

    # Stopped part way, it goes on with the paragraphs not asked yet; asked again after it finished, the whole book
    asked: list[list[str]] = []

    def note_only(payload, _req):
        asked.append([p["unit_id"] for p in payload["pairs"]])
        return {"names": [], "address": []}

    llm_note = FakeLLM(models=[cfg.openrouter.model], responders={"official_extract": note_only})
    seen: list[tuple[int, int]] = []
    kw = {"log": lambda _: None, "chunk_size": 2, "progress": lambda done, total: seen.append((done, total))}
    part = extract_official_naming(conn, cfg, v1, llm_note, stop=lambda: len(asked) >= 1, **kw)
    assert len(asked) == 1 and seen[-1] == (1, 3) and part["chunks_left"] == 2
    none = extract_official_naming(conn, cfg, v1, llm_note, budget_usd=0.0, **kw)  # the budget is no end either
    assert len(asked) == 1 and none["chunks_left"] == 2
    extract_official_naming(conn, cfg, v1, llm_note, **kw)
    flat = [u for chunk in asked for u in chunk]
    assert len(flat) == len(set(flat)) == 5 and seen[-1] == (2, 2)
    asked.clear()
    extract_official_naming(conn, cfg, v1, llm_note, **kw)
    assert sum(map(len, asked)) == 5

    # Import volume 2 in the SAME series and check that official_examples appear in volume 2's translation context!
    conn2, v2, _ = ws.import_book(ja_v2, series="星辰記", volume=2)
    assert conn2 is conn
    from ncte.analysis.scene import segment_book
    segment_book(conn, cfg, v2.id)
    scene_v2 = conn.execute("SELECT * FROM scenes WHERE book_id=? ORDER BY seq LIMIT 1", (v2.id,)).fetchone()
    units_v2 = conn.execute("SELECT * FROM units WHERE book_id=? AND scene_id=? ORDER BY ordinal",
                            (v2.id, scene_v2["id"])).fetchall()
    ctx = memory_context(conn, v2.id, scene=scene_v2, batch_rows=units_v2)
    by_ja = {c["name_ja"]: c for c in ctx["characters"]}
    assert "official_examples" in by_ja["カイト"]
    assert any("美奈姊" in ex["zh"] for ex in by_ja["カイト"]["official_examples"])
    assert "official_examples" in by_ja["ミナ"]
    assert any("準備好了嗎" in ex["zh"] for ex in by_ja["ミナ"]["official_examples"])

    # Status helper and move_book preserve official tables
    st = official_status(conn, v1.id)
    assert st["aligned"] and st["aligned_units"] == 5 and st["voice_examples"] >= 2
    refresh_official_voice_examples(conn, v1.id)
    moved = move_book(ws, v1.id, "星辰記（搬家後）", volume=1)
    assert moved["official_editions"] == 1
    assert moved["official_alignments"] == 5
    assert moved["official_voice_examples"] >= 2


# ------------------------------------------------------------------ names and lines that are really theirs (ADR-122)
JA = ["カイトは朝の市場を歩いていた。",
      "「行くぞ」とカイトが言うと、「待って、置いていかないで」とミナが答えた。",
      "カイトは剣を抜いた。", "ミナは空を見上げて笑った。", "カイトは扉を開けて外に出た。"]
ZH = ["海斗走在早晨的市場裡。", "「走吧。」海斗說完，美奈便回答「等等，別丟下我」。",
      "海斗拔出了劍。", "美奈仰望天空笑了。", "阿斗打開門走了出去。"]


def _aligned(tmp_path: Path, zh: list[str] | None = None):
    cfg = Config()
    cfg.app.workspace = str(tmp_path / "ws")
    conn, book, _ = Workspace(cfg).import_book(_make_epub(tmp_path / "j.epub", "星 1", [("第一章", JA)]), series="星", volume=1)
    with Transaction(conn):
        for cid, name in (("c_1", "カイト"), ("c_2", "ミナ")):
            conn.execute("INSERT INTO characters(id, book_id, canonical_name, known_from_ordinal, origin, "
                         "created_at, updated_at) VALUES (?,?,?,0,'llm',?,?)",
                         (cid, book.id, name, utcnow(), utcnow()))
    res = align_official_epub(conn, book.id, _make_epub(tmp_path / "z.epub", "星 1 中文版", [("第一章", zh or ZH)], lang="zh-TW"))
    return cfg, conn, book, res


def test_a_voice_example_is_the_characters_own_line(tmp_path: Path):
    """It was the whole Chinese paragraph: ミナ's reply was shown as how カイト speaks."""
    _, conn, book, _ = _aligned(tmp_path)
    unit = conn.execute("SELECT id FROM units WHERE book_id=? AND plain_text=?", (book.id, JA[1])).fetchone()[0]

    def speakers(*cids: str) -> list[tuple[str, str]]:
        with Transaction(conn):
            conn.execute("DELETE FROM utterances")
            for i, (cid, text) in enumerate(zip(cids, ("行くぞ", "待って、置いていかないで"), strict=False)):
                conn.execute("INSERT INTO utterances(id, book_id, unit_id, quote_index, quote_start, quote_end, quote_text, "
                             "speaker_id_nullable, status, resolution_source, updated_at) "
                             "VALUES (?,?,?,?,0,1,?,?,'explicit','llm',?)",
                             (f"q{i}", book.id, unit, i, text, cid, utcnow()))
            refresh_official_voice_examples(conn, book.id)
        return [tuple(r) for r in conn.execute("SELECT character_id, zh_text FROM official_voice_examples ORDER BY 1")]

    assert speakers("c_1", "c_2") == [("c_1", "「走吧。」"), ("c_2", "「等等，別丟下我」")]
    assert speakers("c_1") == []  # one line on one side, two on the other: whose is whose cannot be told


def test_an_official_name_is_the_one_used_most(tmp_path: Path):
    """The last batch won: one 阿斗 replaced the 海斗 of every other paragraph."""
    cfg, conn, book, _ = _aligned(tmp_path)

    def names(payload, _req):
        return {"names": [{"ja": "カイト", "zh": z, "category": "character", "unit_id": p["unit_id"], "note": ""}
                          for p in payload["pairs"] if "カイト" in p["ja"] for z in ("海斗", "阿斗") if z in p["zh"]],
                "address": []}

    llm = FakeLLM(models=[cfg.openrouter.model], responders={"official_extract": names})
    extract_official_naming(conn, cfg, book, llm, chunk_size=2, log=lambda _: None)
    assert tuple(conn.execute("SELECT target_term, origin FROM glossary WHERE source_term='カイト'").fetchone()) == (
        "海斗", "official")


def test_a_name_a_person_chose_stays_though_no_glossary_entry_had_it(tmp_path: Path):
    _, conn, book, _ = _aligned(tmp_path)
    with Transaction(conn):
        conn.execute("INSERT INTO naming_proposals(book_id, kind, ref, label, chosen_zh, options_json, context_json, "
                     "status, created_at) VALUES (?,'name','ミナ','ミナ','米娜',?,'{}','pending',?)", (book.id, json.dumps([{"zh": "米娜"}, {"zh": "米奈"}]), utcnow()))
        pid = conn.execute("SELECT id FROM naming_proposals").fetchone()[0]
    decide(conn, book.id, pid, "米奈")
    assert conn.execute("SELECT display_name_zh FROM characters WHERE id='c_2'").fetchone()[0] == "米奈"
    with Transaction(conn):
        assert set_official_glossary(conn, book.id, "ミナ", "美奈", category="character") is False
    assert conn.execute("SELECT display_name_zh FROM characters WHERE id='c_2'").fetchone()[0] == "米奈"


def test_a_refused_batch_does_not_end_the_extraction(tmp_path: Path):
    """One paragraph the content filter refuses kept every later batch from being asked, each time."""
    cfg, conn, book, _ = _aligned(tmp_path)
    asked: list[str] = []
    down = {"on": True}

    def answer(payload, _req):
        text = "".join(p["ja"] for p in payload["pairs"])
        if "剣" in text:
            raise ContentBlockedError("content filter")
        if "扉" in text and down["on"]:
            raise RequestRejectedError("rejected")
        asked.extend(p["unit_id"] for p in payload["pairs"])
        return {"names": [], "address": []}

    llm = FakeLLM(models=[cfg.openrouter.model], responders={"official_extract": answer})
    first = extract_official_naming(conn, cfg, book, llm, chunk_size=2, log=lambda _: None)
    assert first["refused"] == 2 and first["chunks_left"] == 1 and len(asked) == 2
    down["on"] = False
    second = extract_official_naming(conn, cfg, book, llm, chunk_size=2, log=lambda _: None)
    assert second["chunks_left"] == 0 and len(asked) == len(set(asked)) == 4  # what was answered is not asked again


@pytest.mark.parametrize("right", [True, False])
def test_a_chinese_edition_of_another_volume_is_noticed(tmp_path: Path, right: bool):
    other = ["那天夜裡下起了雨，街上一個人也沒有，只有遠處的燈還亮著，像是在等誰回家一樣。", "「是誰？」",
             "她沒有回答。", "「三年前的事，你還記得嗎？我一直想問你這件事，可是總找不到機會開口。」", "門關上了。"]
    _, conn, book, res = _aligned(tmp_path, None if right else other)
    assert res["doubtful"] is (not right) and official_status(conn, book.id)["doubtful"] is (not right)
