"""ADR-116: read-only series memory building, official Chinese edition alignment, naming extraction & voice examples."""

from __future__ import annotations

import zipfile
from pathlib import Path

from ncte.analysis.naming import build_naming_payload
from ncte.analysis.official import (
    align_official_epub,
    extract_official_naming,
    official_status,
    refresh_official_voice_examples,
)
from ncte.config import Config
from ncte.llm.fake import FakeLLM, default_scene_analyze
from ncte.memory.db import Transaction
from ncte.memory.repository import set_glossary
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
