"""Tests for cross-volume relations/impressions, whole-book impression fact spread, and scene relation recency."""

from __future__ import annotations

from pathlib import Path

from ncte.analysis import impressions
from ncte.analysis.scene import _relations_so_far
from ncte.llm.schemas import ImpressionsOutput
from ncte.memory import repository as repo
from ncte.memory import visibility as vis
from ncte.memory.db import connect, migrate, utcnow
from ncte.memory.retrieval import memory_context


def _setup_series_db(tmp_path: Path):
    conn = connect(tmp_path / "ncte.db")
    migrate(conn)
    conn.execute(
        "INSERT INTO series(id, title, slug, created_at) VALUES ('sr1', 'Test Series', 'test-series', ?)",
        (utcnow(),),
    )
    conn.execute(
        "INSERT INTO books(id, source_path, stored_path, sha256, title, import_time, series_id, volume_index) "
        "VALUES ('b1', 'v1.epub', 'v1.epub', 'h1', 'Vol 1', '2026-01-01', 'sr1', 1.0), "
        "('b2', 'v2.epub', 'v2.epub', 'h2', 'Vol 2', '2026-01-02', 'sr1', 2.0)"
    )
    conn.execute(
        "INSERT INTO resources(id, book_id, href, media_type, manifest_id, sha256, size) "
        "VALUES ('r1', 'b1', 'ch1.xhtml', 'application/xhtml+xml', 'ch1', 'hr1', 100), "
        "('r2', 'b2', 'ch1.xhtml', 'application/xhtml+xml', 'ch1', 'hr2', 100)"
    )
    conn.execute(
        "INSERT INTO units(id, book_id, resource_id, resource_href, spine_index, ordinal, xpath, kind, source_text, "
        "plain_text, inline_map_json, ruby_count, translatable, source_hash, scene_id) "
        "VALUES ('u1', 'b1', 'r1', 'ch1.xhtml', 0, 1, '/p[1]', 'text', '「行くぞ」', '「行くぞ」', '{}', 0, 1, 'hu1', 's1'), "
        "('u2', 'b1', 'r1', 'ch1.xhtml', 0, 2, '/p[2]', 'text', '「はい」', '「はい」', '{}', 0, 1, 'hu2', 's1'), "
        "('u3', 'b1', 'r1', 'ch1.xhtml', 0, 3, '/p[3]', 'text', '「了解」', '「了解」', '{}', 0, 1, 'hu3', 's1'), "
        "('v1', 'b2', 'r2', 'ch1.xhtml', 0, 10, '/p[1]', 'text', '「また会ったな」', '「また会ったな」', '{}', 0, 1, 'hv1', 's2'), "
        "('v2', 'b2', 'r2', 'ch1.xhtml', 0, 20, '/p[2]', 'text', '「うん」', '「うん」', '{}', 0, 1, 'hv2', 's2'), "
        "('v3', 'b2', 'r2', 'ch1.xhtml', 0, 30, '/p[3]', 'text', '「そうだね」', '「そうだね」', '{}', 0, 1, 'hv3', 's2')"
    )
    conn.execute(
        "INSERT INTO scenes(book_id, id, seq, spine_index, start_unit_id, end_unit_id, start_ordinal, end_ordinal, "
        "break_reason, state_json, version) VALUES "
        "('b1', 's1', 1, 0, 'u1', 'u3', 1, 3, 'chapter', '{}', 1), "
        "('b2', 's2', 1, 0, 'v1', 'v3', 10, 30, 'chapter', '{}', 1)"
    )
    conn.commit()
    return conn


def _add_char(conn, cid: str, book_id: str, name_ja: str, name_zh: str, ordinal: int = 1, is_narrator: int = 0):
    conn.execute(
        "INSERT INTO characters(id, book_id, canonical_name, display_name_zh, aliases_json, known_from_unit_id, "
        "known_from_ordinal, status, origin, created_at, updated_at, is_narrator) "
        "VALUES (?,?,?,?,'[]',?,?,'confirmed','llm',?,?,?)",
        (cid, book_id, name_ja, name_zh, "u1" if book_id == "b1" else "v1", ordinal, utcnow(), utcnow(), is_narrator),
    )


def _add_utt(conn, uid: str, book_id: str, unit_id: str, scene_id: str, speaker_id: str, text: str):
    conn.execute(
        "INSERT INTO utterances(id, book_id, unit_id, scene_id, quote_index, quote_start, quote_end, quote_text, "
        "speaker_id_nullable, status, resolution_source, notes_json, updated_at) "
        "VALUES (?,?,?,?,0,0,?,?,?,'explicit','tag','[]',?)",
        (uid, book_id, unit_id, scene_id, len(text), text, speaker_id, utcnow()),
    )


def test_impressions_spreads_facts_across_book_and_excludes_retired_relations(tmp_path: Path):
    conn = _setup_series_db(tmp_path)
    _add_char(conn, "c_a", "b1", "アキ", "亞紀", 1)
    _add_char(conn, "c_b", "b1", "レン", "蓮", 1)
    _add_char(conn, "c_c", "b1", "ユイ", "由衣", 1)
    for i, uid in enumerate(("u1", "u2", "u3"), 1):
        _add_utt(conn, f"q_a{i}", "b1", uid, "s1", "c_a", f"「台詞{i}」")
    for i in range(1, 21):
        conn.execute(
            "INSERT INTO facts(id, book_id, scene_id, subject, predicate, object, fact_type, certainty, fact_json, "
            "evidence_unit_ids_json, evidence_quote, first_revealed_unit_id, first_revealed_ordinal, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,'{}','[]',?,'u1',?,?)",
            (f"f_{i:02d}", "b1", "s1", "c_a", "特徴", f"事實{i}", "objective", "explicit", f"引用{i}", i * 10, utcnow()),
        )
    # Retired relation in b1, active relation in b1, future relation in b2
    conn.execute(
        "INSERT INTO relations(book_id, a_id, b_id, relation_zh, a_is, b_is, since_ordinal, until_ordinal, "
        "fact_ids_json, reason, created_at) VALUES "
        "('b1', 'c_a', 'c_b', '敵對', '敵人', '敵人', 1, 50, '[]', 'old', ?), "
        "('b1', 'c_a', 'c_b', '夥伴', '夥伴', '夥伴', 50, NULL, '[]', 'now', ?), "
        "('b2', 'c_a', 'c_c', '師徒', '師父', '徒弟', 5, NULL, '[]', 'future', ?)",
        (utcnow(), utcnow(), utcnow()),
    )
    conn.commit()

    reqs = impressions.requests(conn, "b1")
    assert len(reqs) == 1
    payload, _ = reqs[0]
    char_a = next(x for x in payload["characters"] if x["name"] == "亞紀")
    fact_ordinals = [f["at"] for f in char_a["facts"]]
    assert len(fact_ordinals) == impressions.FACTS
    assert fact_ordinals[0] == 10
    assert fact_ordinals[-1] == 200  # includes late-book reveal, not just earliest 8
    assert any(50 <= o <= 150 for o in fact_ordinals)  # includes mid-book facts
    assert any("夥伴" in r for r in char_a["relations"])
    assert not any("敵對" in r for r in char_a["relations"])  # retired relation excluded
    assert not any("師父" in r for r in char_a["relations"])  # future volume excluded


def test_impressions_cross_volume_preserve_and_horizon(tmp_path: Path):
    conn = _setup_series_db(tmp_path)
    _add_char(conn, "c_a", "b1", "アキ", "亞紀", 1)
    _add_char(conn, "c_b", "b1", "レン", "蓮", 1)
    for i, uid in enumerate(("u1", "u2", "u3"), 1):
        _add_utt(conn, f"q1_{i}", "b1", uid, "s1", "c_a", f"「v1-{i}」")
    for i, uid in enumerate(("v1", "v2", "v3"), 1):
        _add_utt(conn, f"q2_{i}", "b2", uid, "s2", "c_a", f"「v2-{i}」")
    conn.execute(
        "INSERT INTO relations(book_id, a_id, b_id, relation_zh, a_is, b_is, since_ordinal, until_ordinal, "
        "fact_ids_json, reason, created_at) VALUES "
        "('b1', 'c_a', 'c_b', '搭檔', '搭檔', '搭檔', 1, NULL, '[]', 'v1', ?)",
        (utcnow(),),
    )
    conn.commit()

    # Volume 1 impression
    _, lk1 = impressions.requests(conn, "b1")[0]
    ev1 = next(iter(lk1["_ev"]))
    out1 = ImpressionsOutput.model_validate({"impressions": [
        {"ref": "c1", "personality": "冷靜", "voice": "短句寡言", "role": "主角", "evidence": [ev1]},
    ]})
    impressions.apply(conn, "b1", [(out1, lk1)])

    # Volume 2 request includes Volume 1's active relation
    req2, lk2 = impressions.requests(conn, "b2")[0]
    char_a2 = next(x for x in req2["characters"] if x["name"] == "亞紀")
    assert any("搭檔" in r for r in char_a2["relations"])

    # Volume 2 impression does NOT wipe Volume 1's impression row
    ev2 = next(iter(lk2["_ev"]))  # ordinal 10
    out2 = ImpressionsOutput.model_validate({"impressions": [
        {"ref": "c1", "personality": "溫柔", "voice": "語氣柔和", "role": "主角", "evidence": [ev2]},
    ]})
    impressions.apply(conn, "b2", [(out2, lk2)])

    all_rows = repo.impressions_of(conn, "c_a")
    assert [r["book_id"] for r in all_rows] == ["b1", "b2"]

    # In Volume 1: never leaks Volume 2 even at high ordinal or None
    assert repo.impression_at(conn, "c_a", 999, book_id="b1")["voice"] == "短句寡言"
    assert repo.impression_at(conn, "c_a", None, book_id="b1")["voice"] == "短句寡言"
    # In Volume 2 before ordinal 10: falls back to Volume 1's impression
    assert repo.impression_at(conn, "c_a", 5, book_id="b2")["voice"] == "短句寡言"
    # In Volume 2 at/after ordinal 10: switches to Volume 2's impression
    assert repo.impression_at(conn, "c_a", 10, book_id="b2")["voice"] == "語氣柔和"


def test_visible_relations_pair_relations_and_memory_context_cross_volume(tmp_path: Path):
    conn = _setup_series_db(tmp_path)
    _add_char(conn, "c_a", "b1", "アキ", "亞紀", 1)
    _add_char(conn, "c_b", "b1", "レン", "蓮", 1)
    _add_utt(conn, "q_v2", "b2", "v1", "s2", "c_a", "「また会ったな」")
    _add_utt(conn, "q_v2b", "b2", "v2", "s2", "c_b", "「うん」")
    conn.execute(
        "INSERT INTO relations(book_id, a_id, b_id, relation_zh, a_is, b_is, since_ordinal, until_ordinal, "
        "fact_ids_json, reason, created_at, certainty) VALUES "
        "('b1', 'c_a', 'c_b', '學長學妹', '學妹', '學長', 1, NULL, '[]', 'v1', ?, 'inferred'), "
        "('b2', 'c_a', 'c_b', '學長學妹', '學妹', '學長', 5, NULL, '[]', 'v2-confirmed', ?, 'explicit'), "
        "('b1', 'c_a', 'c_b', '陌生人', '陌生人', '陌生人', 0, 1, '[]', 'replaced', ?, 'explicit')",
        (utcnow(), utcnow(), utcnow()),
    )
    conn.commit()

    # In b1 at ordinal 2: retired relation excluded, future b2 relation excluded
    v1_rels = vis.visible_relations(conn, "b1", 2)
    assert [r["relation_zh"] for r in v1_rels] == ["學長學妹"]
    assert v1_rels[0]["certainty"] == "inferred"

    # pair_relations cross-volume
    names = {"c_a": "亞紀", "c_b": "蓮"}
    pr_v1 = repo.pair_relations(conn, "b1", "c_a", "c_b", names, at=2)
    assert pr_v1 == ["亞紀是蓮的學妹（推測）", "蓮是亞紀的學長（推測）"]
    pr_v2 = repo.pair_relations(conn, "b2", "c_a", "c_b", names, at=10)
    assert "亞紀是蓮的學妹" in pr_v2

    # memory_context in b2 shows b1 relation and deduplicates confirmed over inferred
    scene2 = conn.execute("SELECT * FROM scenes WHERE id='s2'").fetchone()
    rows2 = conn.execute("SELECT * FROM units WHERE id='v1'").fetchall()
    ctx = memory_context(conn, "b2", scene=scene2, batch_rows=rows2)
    card_a = next(c for c in ctx["characters"] if c["character_id"] == "c_a")
    assert card_a["relations"] == [{"with": "蓮", "is": "學妹"}]


def test_scene_relations_so_far_replaces_stale_notes_and_keeps_latest_six(tmp_path: Path):
    conn = _setup_series_db(tmp_path)
    _add_char(conn, "c_a", "b1", "アキ", "亞紀", 1)
    for i in range(1, 9):
        _add_char(conn, f"c_{i}", "b1", f"キャラ{i}", f"角色{i}", 1)
    # Volume 1 established relation with c_1
    conn.execute(
        "INSERT INTO relations(book_id, a_id, b_id, relation_zh, a_is, b_is, since_ordinal, until_ordinal, "
        "fact_ids_json, reason, created_at) VALUES "
        "('b1', 'c_a', 'c_1', '師徒', '徒弟', '師父', 1, NULL, '[]', 'v1', ?)",
        (utcnow(),),
    )
    # How they feel about each other changes; who they are to each other is not undone by it (ADR-121)
    conn.execute(
        "INSERT INTO relation_notes(book_id, scene_id, a_id, b_id, relation_zh, a_is, b_is, kind, "
        "evidence_unit_ids_json, evidence_quote, first_ordinal, created_at) VALUES "
        "('b2', 's2', 'c_a', 'c_2', '戒心', '戒備的人', '戒備的對象', 'feeling', '[]', 'old', 2, ?), "
        "('b2', 's2', 'c_a', 'c_2', '同事', '同事', '同事', 'identity', '[]', 'who they are', 5, ?), "
        "('b2', 's2', 'c_a', 'c_2', '信任', '信任的人', '信任的對象', 'feeling', '[]', 'new', 12, ?)",
        (utcnow(), utcnow(), utcnow()),
    )
    # Add 6 more later notes (c_3..c_8) so total > 6
    for i in range(3, 9):
        conn.execute(
            "INSERT INTO relation_notes(book_id, scene_id, a_id, b_id, relation_zh, a_is, b_is, kind, "
            "evidence_unit_ids_json, evidence_quote, first_ordinal, created_at) VALUES "
            "('b2', 's2', 'c_a', ?, '友人', '友人', '友人', 'identity', '[]', 'q', ?, ?)",
            (f"c_{i}", 10 + i * 2, utcnow()),
        )
    conn.commit()

    # At ordinal 15 in b2: sees v1 established relation + who c_2 is + the latest feeling (not the earlier one)
    kin15 = _relations_so_far(conn, "b2", 15)
    assert "角色1的師父" not in kin15["c_a"]  # b_is for c_a is 徒弟, so for c_a it says 角色1的徒弟
    assert "角色1的徒弟" in kin15["c_a"]
    assert "角色2的同事" in kin15["c_a"]
    assert "角色2的信任的人" in kin15["c_a"] and not any("戒備" in x for x in kin15["c_a"])

    # At ordinal 40 in b2: capped at 6 most recent (c_3..c_8), NOT earliest 6
    kin40 = _relations_so_far(conn, "b2", 40)
    assert len(kin40["c_a"]) == 6
    assert "角色8的友人" in kin40["c_a"]
    assert "角色3的友人" in kin40["c_a"]
    assert "角色1的徒弟" not in kin40["c_a"]


def test_relations_note_anchors_expand_neighbor_paragraphs(tmp_path: Path):
    from ncte.analysis import relations

    conn = _setup_series_db(tmp_path)
    _add_char(conn, "c_a", "b1", "カイト", "凱特", 1)
    _add_char(conn, "c_b", "b1", "ミナ", "美奈", 1)
    # Replace b1 units with a pronoun-continuation passage where proper names do NOT co-occur
    conn.execute("DELETE FROM units WHERE book_id='b1'")
    texts = [
        "森の奥にある小さな屋敷に着いた。",
        "そこで彼を待っていたのは、幼馴染みの娘だった。",
        "正式な婚姻はまだ結んでおらず、外の恋人として会っていた。",
        "外は静かな夜だった。",
    ]
    for i, t in enumerate(texts, 1):
        conn.execute(
            "INSERT INTO units(id, book_id, resource_id, resource_href, spine_index, ordinal, xpath, kind, source_text, "
            "plain_text, inline_map_json, ruby_count, translatable, source_hash, scene_id) "
            "VALUES (?, 'b1', 'r1', 'ch1.xhtml', 0, ?, ?, 'text', ?, ?, '{}', 0, 1, ?, 's1')",
            (f"p{i}", i, f"/p[{i}]", t, t, f"hp{i}"),
        )
    conn.execute("UPDATE scenes SET start_unit_id='p1', end_unit_id='p4', start_ordinal=1, end_ordinal=4 WHERE id='s1'")
    conn.execute(
        "INSERT INTO relation_notes(book_id, scene_id, a_id, b_id, relation_zh, a_is, b_is, kind, "
        "evidence_unit_ids_json, evidence_quote, first_ordinal, created_at) VALUES "
        "('b1', 's1', 'c_a', 'c_b', '戀人', '戀人', '戀人', 'feeling', '[\"p2\"]', '幼馴染みの娘', 2, ?)",
        (utcnow(),),
    )
    conn.commit()

    pairs, _ = relations.candidate_pairs(conn, "b1")
    pair_ab = next(p for p in pairs if {p["a"], p["b"]} == {"c_a", "c_b"})
    assert pair_ab["passages"]
    joined = " ".join(x["text"] for x in pair_ab["passages"])
    assert "幼馴染みの娘" in joined
    assert "正式な婚姻はまだ結んでおらず" in joined  # ±1 neighbor expanded even without proper names!


def test_relations_requests_spread_facts_across_book(tmp_path: Path):
    from ncte.analysis import relations

    conn = _setup_series_db(tmp_path)
    _add_char(conn, "c_a", "b1", "カイト", "凱特", 1)
    _add_char(conn, "c_b", "b1", "ミナ", "美奈", 1)
    for i in range(1, 26):
        conn.execute(
            "INSERT INTO facts(id, book_id, scene_id, subject, predicate, object, fact_type, certainty, fact_json, "
            "evidence_unit_ids_json, evidence_quote, first_revealed_unit_id, first_revealed_ordinal, object_ref, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,'{}','[]',?,'u1',?,'c_b',?)",
            (f"rf_{i:02d}", "b1", "s1", "c_a", "關係", f"事件{i}", "objective", "explicit", f"證據{i}", i * 10, utcnow()),
        )
    conn.commit()

    pairs, chars = relations.candidate_pairs(conn, "b1")
    req, _ = relations.requests(pairs, chars)[0]
    p = req["pairs"][0]
    ats = [f["at"] for f in p["facts"]]
    assert len(ats) == relations.MAX_EVIDENCE
    assert ats[0] == 10
    assert ats[-1] == 250
    assert any(80 <= o <= 180 for o in ats)


def test_relations_cross_volume_prior_and_context(tmp_path: Path):
    from ncte.analysis import relations

    conn = _setup_series_db(tmp_path)
    _add_char(conn, "c_a", "b1", "アキ", "亞紀", 1)
    _add_char(conn, "c_b", "b1", "レン", "蓮", 1)
    _add_char(conn, "c_c", "b1", "ユイ", "由衣", 1)
    _add_char(conn, "c_d", "b1", "ソラ", "空", 1)
    # Volume 1 active relations: (a, b) and (a, c) and (c, d)
    conn.execute(
        "INSERT INTO relations(book_id, a_id, b_id, relation_zh, a_is, b_is, since_ordinal, until_ordinal, "
        "fact_ids_json, reason, created_at, kind, certainty) VALUES "
        "('b1', 'c_a', 'c_b', '搭檔', '搭檔', '搭檔', 1, NULL, '[]', 'v1', ?, 'identity', 'explicit'), "
        "('b1', 'c_a', 'c_c', '夫妻', '丈夫', '妻子', 1, NULL, '[]', 'v1', ?, 'identity', 'explicit'), "
        "('b1', 'c_c', 'c_d', '兄妹', '妹妹', '哥哥', 1, NULL, '[]', 'v1', ?, 'identity', 'explicit')",
        (utcnow(), utcnow(), utcnow()),
    )
    # In Volume 2, only (a, b) has a new note; (c, d) has zero Volume 2 interaction
    conn.execute(
        "INSERT INTO relation_notes(book_id, scene_id, a_id, b_id, relation_zh, a_is, b_is, kind, "
        "evidence_unit_ids_json, evidence_quote, first_ordinal, created_at) VALUES "
        "('b2', 's2', 'c_a', 'c_b', '戀人', '男友', '女友', 'feeling', '[]', '好き', 12, ?)",
        (utcnow(),),
    )
    conn.commit()

    pairs, chars = relations.candidate_pairs(conn, "b2")
    pair_keys = {(p["a"], p["b"]) for p in pairs}
    assert ("c_a", "c_b") in pair_keys
    assert ("c_c", "c_d") not in pair_keys  # non-interacting Vol 1 pair must NOT be recreated

    req, _ = relations.requests(pairs, chars)[0]
    p_ab = req["pairs"][0]
    assert any("搭檔" in x for x in p_ab.get("prior_relations", []))
    assert any("〔前卷〕" in c["text"] and "夫妻" in c["text"] for c in p_ab.get("context", []))


def test_wordplay_for_shares_series_notes_and_respects_horizon(tmp_path: Path):
    from ncte.memory.retrieval import wordplay_for

    conn = _setup_series_db(tmp_path)
    _add_char(conn, "c_a", "b1", "アキ", "亞紀", 1)
    # Add text containing recurring puns and a character-name pun
    conn.execute(
        "INSERT INTO units(id, book_id, resource_id, resource_href, spine_index, ordinal, xpath, kind, source_text, "
        "plain_text, inline_map_json, ruby_count, translatable, source_hash, scene_id) VALUES "
        "('u_pun', 'b1', 'r1', 'ch1.xhtml', 0, 5, '/p[5]', 'text', '猫の手も借りたいしアキも笑う', '猫の手も借りたいしアキも笑う', '{}', 0, 1, 'hp1', 's1'), "
        "('v_cur', 'b2', 'r2', 'ch1.xhtml', 0, 15, '/p[4]', 'text', 'また猫の手だ！そして星の歌とアキ。', 'また猫の手だ！そして星の歌とアキ。', '{}', 0, 1, 'hp2', 's2'), "
        "('v_fut', 'b2', 'r2', 'ch1.xhtml', 0, 99, '/p[5]', 'text', '星の歌の伏線', '星の歌の伏線', '{}', 0, 1, 'hp3', 's2')"
    )
    conn.execute(
        "INSERT INTO reader_notes(book_id, unit_id, scene_id, term, explanation, note_zh, evidence_quote, origin, created_at) VALUES "
        "('b1', 'u_pun', 's1', '猫の手', '慣用語：忙到連貓手都想借', '慣用語', '猫の手', 'llm', ?), "
        "('b1', 'u_pun', 's1', 'アキ', '與「秋」同音', '日文與秋同音', 'アキ', 'llm', ?), "
        "('b2', 'v_cur', 's2', '星の歌', '本段雙關', '本段註釋', '星の歌', 'llm', ?), "
        "('b2', 'v_fut', 's2', '星の歌', '後文揭露的雙關', NULL, '星の歌', 'llm', ?)",
        (utcnow(), utcnow(), utcnow(), utcnow()),
    )
    conn.execute(
        "INSERT INTO reader_notes(book_id, unit_id, scene_id, term, explanation, note_zh, evidence_quote, origin, created_at) VALUES "
        "('b2', 'v_fut', 's2', '猫の手', '未來劇透筆記', NULL, '猫の手', 'llm', ?)",
        (utcnow(),),
    )
    conn.commit()

    batch = conn.execute("SELECT * FROM units WHERE id='v_cur'").fetchall()
    got = wordplay_for(conn, "b2", batch)
    by_term = {g["term"]: g for g in got}
    assert by_term["星の歌"]["unit_id"] == "v_cur"
    assert by_term["星の歌"]["explanation"] == "本段雙關"
    assert by_term["星の歌"]["note"] == "本段註釋"
    assert by_term["猫の手"]["earlier_note"] is True
    assert by_term["猫の手"]["explanation"] == "慣用語：忙到連貓手都想借"  # NOT the future ordinal 99 note!
    assert "note" not in by_term["猫の手"]  # earlier recurring note omits footnote to avoid repeating
    assert "アキ" not in by_term  # character-name pun does not spam later batches

    # Direct unit still receives its character-name pun with footnote
    direct_batch = conn.execute("SELECT * FROM units WHERE id='u_pun'").fetchall()
    direct_by_term = {g["term"]: g for g in wordplay_for(conn, "b1", direct_batch)}
    assert direct_by_term["アキ"]["note"] == "日文與秋同音"


def test_house_style_preserves_and_merges_across_volumes(tmp_path: Path):
    from ncte.analysis import house_style
    from ncte.llm.schemas import HouseStyleOutput
    from ncte.memory.style import SeriesStyle, VolumeStyle, load_style, save_style

    conn = _setup_series_db(tmp_path)
    _add_char(conn, "c_v1", "b1", "カイト", "凱特", 1)
    _add_char(conn, "c_v2", "b2", "ミナ", "美奈", 10)
    save_style(conn, "b1", SeriesStyle(
        honorifics="explicit",
        honorifics_reason="貴族社會階級分明",
        rules=["様一律譯作大人"],
        voices={"カイト": "「〜ですぞ」譯作「〜呀」（老派紳士）"},
        auto=True,
        volumes={"b1": VolumeStyle(rules=["様一律譯作大人"], voices={"カイト": "「〜ですぞ」譯作「〜呀」（老派紳士）"})},
    ))
    conn.commit()

    # Volume 2 request includes existing_style from Volume 1
    req2, _ = house_style.request(conn, "b2")
    assert req2["existing_style"]["honorifics"] == "explicit"
    assert req2["existing_style"]["rules"] == [{"ref": "r1", "rule": "様一律譯作大人"}]
    assert "カイト" in req2["existing_style"]["voices"]

    # Volume 2 apply keeps honorifics, merges rules (deduped), keeps Vol 1 voices alongside Vol 2 voices
    parsed2 = HouseStyleOutput.model_validate({
        "honorifics": "omit",
        "honorifics_reason": "嘗試改變",
        "habits": [{"ref": "c1", "habit_ja": "〜っす", "render_zh": "〜啦", "note": "輕快"}],
        "rules": ["様一律譯作大人", "先輩譯作學姊"],
    })
    house_style.apply(conn, "b2", parsed2, {"c1": "c_v2"})
    merged = load_style(conn, "b2")
    assert merged.honorifics == "explicit"
    assert merged.honorifics_reason == "貴族社會階級分明"
    assert merged.rules == ["様一律譯作大人", "先輩譯作學姊"]
    assert "カイト" in merged.voices and "ミナ" in merged.voices

    # Vol 1 read again replaces what vol 1 set; what vol 2 set (and is translated with) stays (ADR-121)
    parsed1 = HouseStyleOutput.model_validate({
        "honorifics": "omit",
        "honorifics_reason": "單書重定",
        "habits": [],
        "rules": ["新規則"],
    })
    house_style.apply(conn, "b1", parsed1, {})
    replaced = load_style(conn, "b1")
    assert replaced.honorifics == "explicit"
    assert replaced.rules == ["新規則", "様一律譯作大人", "先輩譯作學姊"]
    assert set(replaced.voices) == {"ミナ"}



def test_house_style_new_volume_rules_survive_a_full_list(tmp_path: Path):
    """A series whose rules already fill the list still takes a later volume's own rules; the rules the model folds
    into a new one (``drop_rules``) go, and nothing is dropped without being counted (ADR-120)."""
    from ncte.analysis import house_style
    from ncte.llm.schemas import HouseStyleOutput
    from ncte.memory.style import SeriesStyle, load_style, save_style

    conn = _setup_series_db(tmp_path)
    old = [f"舊規則{i}" for i in range(1, 11)]
    save_style(conn, "b1", SeriesStyle(rules=old, auto=True))
    conn.commit()

    req, refs = house_style.request(conn, "b2")
    assert [r["rule"] for r in req["existing_style"]["rules"]] == old
    ref_of = {r["rule"]: r["ref"] for r in req["existing_style"]["rules"]}
    got = house_style.apply(conn, "b2", HouseStyleOutput.model_validate({
        "honorifics": "natural", "rules": ["新規則一", "舊規則二改寫"], "drop_rules": [ref_of["舊規則2"], "r99"]}), refs)
    rules = load_style(conn, "b2").rules
    assert "新規則一" in rules and "舊規則二改寫" in rules
    assert "舊規則2" not in rules
    assert [r for r in old if r != "舊規則2"] == [r for r in rules if r.startswith("舊規則") and r != "舊規則二改寫"]
    assert not got.get("rules_dropped")

    # volume after volume: the newest volume's rules are always kept, the total stays bounded, the loss is reported
    for k in range(3, 6):
        conn.execute("INSERT INTO books(id, source_path, stored_path, sha256, title, import_time, series_id, volume_index) "
                     "VALUES (?,?,?,?,?,'2026-01-03','sr1',?)", (f"b{k}", f"v{k}", f"v{k}", f"h{k}", f"Vol {k}", float(k)))
        parsed = HouseStyleOutput.model_validate(
            {"honorifics": "natural", "rules": [f"第{k}批規則{i}" for i in range(house_style.MAX_RULES)]})
        _, refs = house_style.request(conn, f"b{k}")
        got = house_style.apply(conn, f"b{k}", parsed, refs)
        rules = load_style(conn, f"b{k}").rules
        assert set(parsed.rules) <= set(rules)
        assert len(rules) <= house_style.MAX_SERIES_RULES
    assert got["rules_dropped"] > 0


def _rel_out(a: str, b: str, rel: str, a_is: str, b_is: str, ref: str, replaces: str | None = None) -> dict:
    return {"a": a, "b": b, "relation": rel, "a_is": a_is, "b_is": b_is, "kind": "identity", "certainty": "explicit",
            "facts": [ref], "known_from": ref, "reason": "r", "replaces": replaces}


def test_later_volume_ends_an_earlier_volumes_relation(tmp_path: Path):
    """婚約者 of volume 1 becomes 夫妻 in volume 2: from there on only 夫妻 goes to translation; before it, and in
    volume 1, 婚約者 still holds (ADR-120)."""
    from ncte.analysis import relations
    from ncte.llm.schemas import RelationsOutput

    conn = _setup_series_db(tmp_path)
    _add_char(conn, "c_a", "b1", "アキ", "亞紀", 1)
    _add_char(conn, "c_b", "b1", "レン", "蓮", 1)

    def run(book: str, at: int, out: list[dict]) -> dict[str, int]:
        lk = {"_chars": {"c1": "c_a", "c2": "c_b"}, "_ev": {"n1": ("note", 1, at)}, "_allowed": {"p1": {"n1"}},
              "_pairs": {"p1": ("c_a", "c_b")}}
        stats: dict[str, int] = {}
        relations.apply(conn, book, [(RelationsOutput.model_validate({"relations": out}), lk)], stats=stats)
        return stats

    def names(book: str, at: int | None) -> list[str]:
        return [r["relation_zh"] for r in vis.visible_relations(conn, book, at)]

    vol1 = [_rel_out("c1", "c2", "婚約者", "未婚妻", "未婚夫", "n1")]
    vol2 = [_rel_out("c1", "c2", "夫妻", "妻子", "丈夫", "n1", replaces="婚約者")]
    run("b1", 2, vol1)
    assert names("b2", None) == ["婚約者"]
    run("b2", 20, vol2)
    assert names("b2", None) == ["夫妻"]
    assert names("b2", 19) == ["婚約者"]
    assert names("b1", None) == ["婚約者"]  # the first volume does not know yet
    assert [r["relation_zh"] for r in relations.visible(conn, "b1", 3)] == ["婚約者"]

    run("b1", 2, vol1)  # reading volume 1 again keeps the end volume 2 found
    assert names("b2", None) == ["夫妻"]
    run("b2", 20, [])  # volume 2 read again without it: the end it placed goes too
    assert names("b2", None) == ["婚約者"]
    assert run("b2", 20, [_rel_out("c1", "c2", "夫妻", "妻子", "丈夫", "n1", replaces="宿敵")])["replaces_unmatched"] == 1


def test_group_relation_stays_when_members_have_another_one(tmp_path: Path):
    """主從 with a group is not said again by each member being a 同學 of the same person: only the same relation of
    every member makes the group's line redundant on a map (ADR-120, ADR-121)."""
    from ncte.analysis import relations
    from ncte.llm.schemas import RelationsOutput

    conn = _setup_series_db(tmp_path)
    for cid, ja, zh in (("c_boss", "領主", "領主"), ("c_grp", "従者たち", "隨從們"), ("c_1", "ケン", "肯"),
                        ("c_2", "タロウ", "太郎")):
        _add_char(conn, cid, "b1", ja, zh, 1)
    for m in ("c_1", "c_2"):
        conn.execute("INSERT INTO group_members(group_id, member_id, book_id, reason, created_at) VALUES "
                     "('c_grp', ?, 'b1', 'ev', '2026-01-01')", (m,))
    conn.commit()
    lk = {"_chars": {"c0": "c_boss", "cg": "c_grp", "c1": "c_1", "c2": "c_2"},
          "_ev": {"n1": ("note", 1, 1), "n2": ("note", 2, 2), "n3": ("note", 3, 2)},
          "_allowed": {"p1": {"n1"}, "p2": {"n2"}, "p3": {"n3"}},
          "_pairs": {"p1": ("c_boss", "c_grp"), "p2": ("c_boss", "c_1"), "p3": ("c_boss", "c_2")}}

    def run(rel: str, a_is: str, b_is: str) -> set[str]:
        out = [_rel_out("c0", "cg", "主從", "主人", "隨從", "n1"), _rel_out("c0", "c1", rel, a_is, b_is, "n2"),
               _rel_out("c0", "c2", rel, a_is, b_is, "n3")]
        relations.apply(conn, "b1", [(RelationsOutput.model_validate({"relations": out}), lk)])
        rows = relations.visible(conn, "b1", 3)
        assert "主從" in {r["relation_zh"] for r in rows if "c_grp" in (r["a_id"], r["b_id"])}  # it holds on (ADR-121)
        return {rows[i]["relation_zh"] for i in relations.told_by_members(rows, {"c_grp": {"c_1", "c_2"}})}

    assert run("同學", "同學", "同學") == set()
    assert run("主僕", "主人", "隨從") == {"主從"}  # the same thing in other words: the member's role is the group's
