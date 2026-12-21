"""Tests for descriptive-name promotion, missing display_name_zh backfill, and surname-card guard."""

from __future__ import annotations

import json
from pathlib import Path

from ncte.analysis.memory_update import apply_memory_update
from ncte.analysis.naming import backfill_character_zh, build_naming_payload, promote_descriptive_cards
from ncte.llm.schemas import GlossaryCandidate, MemoryUpdateOutput
from ncte.memory import repository as repo
from ncte.memory.db import connect, migrate
from ncte.memory.visibility import character_view


def _setup_db(tmp_path: Path):
    conn = connect(tmp_path / "ncte.db")
    migrate(conn)
    conn.execute(
        "INSERT INTO books(id, source_path, stored_path, sha256, title, import_time) "
        "VALUES ('b1', 'x.epub', 'x.epub', 'h', 'Test Book', '2026-01-01')"
    )
    conn.execute(
        "INSERT INTO resources(id, book_id, href, media_type, manifest_id, sha256, size) "
        "VALUES ('r1', 'b1', 'ch1.xhtml', 'application/xhtml+xml', 'ch1', 'hr1', 100)"
    )
    conn.execute(
        "INSERT INTO units(id, book_id, resource_id, resource_href, spine_index, ordinal, xpath, kind, source_text, "
        "plain_text, inline_map_json, ruby_count, translatable, source_hash, scene_id) "
        "VALUES ('u1', 'b1', 'r1', 'ch1.xhtml', 0, 1, '/p[1]', 'text', '黒髪の女性が笑った。', '黒髪の女性が笑った。', '{}', 0, 1, 'h1', 's1'), "
        "('u2', 'b1', 'r1', 'ch1.xhtml', 0, 2, '/p[2]', 'text', '彼女の名はクリス・ヴァイスだった。', '彼女の名はクリス・ヴァイスだった。', '{}', 0, 1, 'h2', 's1'), "
        "('u3', 'b1', 'r1', 'ch1.xhtml', 0, 3, '/p[3]', 'text', 'ヴァイス家の屋敷だ。', 'ヴァイス家の屋敷だ。', '{}', 0, 1, 'h3', 's1')"
    )
    conn.execute(
        "INSERT INTO scenes(book_id, id, seq, spine_index, start_unit_id, end_unit_id, start_ordinal, end_ordinal, "
        "break_reason, state_json, version) VALUES ('b1', 's1', 1, 0, 'u1', 'u3', 1, 3, 'chapter', '{}', 1)"
    )
    conn.commit()
    return conn


def test_is_descriptive_name():
    for desc in (
        "流れるような黒髪の女性",
        "眼鏡を掛けた明るい茶髪の青年",
        "一人の貴族",
        "近くの職員",
        "年配の給仕",
        "すれ違った騎士",
        "外に居る者",
        "十数名の騎士",
    ):
        assert repo.is_descriptive_name(desc), desc
    for proper in (
        "星野ミナ",
        "カイル・ヴァイス",
        "クリス",
        "学院長",
        "村長",
        "母親",
        "執事",
        "（敘述者）",
    ):
        assert not repo.is_descriptive_name(proper), proper


def test_promote_character_name_is_spoiler_safe(tmp_path: Path):
    conn = _setup_db(tmp_path)
    cid, _ = repo.upsert_character(
        conn, "b1", "黒髪の女性", name_zh="黑髮女性", aliases=[], unit_id="u1", ordinal=1, origin="scene_analysis"
    )
    repo.ensure_glossary(conn, "b1", "黒髪の女性", "黑髮女性", category="character", origin="memory_update", first_unit_id="u1")
    repo.ensure_glossary(conn, "b1", "クリス・ヴァイス", "克莉絲·維斯", category="character", origin="memory_update", first_unit_id="u2")
    conn.execute(
        "UPDATE characters SET aliases_json=? WHERE id=?",
        (json.dumps(["クリス・ヴァイス", "クリス先生"], ensure_ascii=False), cid),
    )
    repo.note_forms(conn, cid, ["クリス先生"], "b1", 2)
    assert repo.promote_character_name(conn, "b1", cid, "クリス・ヴァイス", ordinal=2) is True
    row = conn.execute("SELECT * FROM characters WHERE id=?", (cid,)).fetchone()
    assert row["canonical_name"] == "クリス・ヴァイス"
    assert row["display_name_zh"] == "克莉絲·維斯"
    assert "黒髪の女性" in json.loads(row["aliases_json"])
    assert "クリス・ヴァイス" not in json.loads(row["aliases_json"])

    # Spoiler safety: before reveal (ordinal 1), only the descriptive name is visible
    early = character_view(conn, "b1", row, 1)
    assert early is not None and early["name_ja"] == "黒髪の女性"
    assert "クリス・ヴァイス" not in early["aliases_ja"]

    # At reveal (ordinal 2), the real name becomes visible
    late = character_view(conn, "b1", row, 2)
    assert late is not None and late["name_ja"] == "クリス・ヴァイス"
    assert late["name_zh"] == "克莉絲·維斯"
    conn.close()


def test_promote_descriptive_cards_from_naming(tmp_path: Path):
    conn = _setup_db(tmp_path)
    cid, _ = repo.upsert_character(
        conn, "b1", "流れるような黒髪の女性", name_zh="柔順黑髮的女性",
        aliases=["クリス・ヴァイス", "クリス先生", "クリス"], unit_id="u1", ordinal=1, origin="scene_analysis",
    )
    repo.ensure_glossary(conn, "b1", "クリス・ヴァイス", "克莉絲·維斯", category="character", origin="memory_update", first_unit_id="u2")
    repo.ensure_glossary(conn, "b1", "クリス先生", "克莉絲老師", category="character", origin="memory_update", first_unit_id="u2")
    assert promote_descriptive_cards(conn, "b1") == 1
    row = conn.execute("SELECT canonical_name, display_name_zh FROM characters WHERE id=?", (cid,)).fetchone()
    assert row["canonical_name"] == "クリス・ヴァイス"
    assert row["display_name_zh"] == "克莉絲·維斯"
    conn.close()


def test_unconfirmed_card_inherits_zh_and_backfill_and_naming(tmp_path: Path):
    conn = _setup_db(tmp_path)
    repo.upsert_character(
        conn, "b1", "母親", name_zh="母親", aliases=[], unit_id="u1", ordinal=1, origin="scene_analysis"
    )
    cid_past, _ = repo.unconfirmed_card(
        conn, "b1", "母親", aliases=[], may_be=[], unit_id="u2", ordinal=2, is_group=False,
        origin="scene_analysis", key="k1", period="前世",
    )
    assert conn.execute("SELECT display_name_zh FROM characters WHERE id=?", (cid_past,)).fetchone()[0] == "母親"

    # A labelled card whose word has no glossary/sibling yet gets included in naming payload and backfilled cleanly
    cid_mom, _ = repo.unconfirmed_card(
        conn, "b1", "お母さん", aliases=[], may_be=[], unit_id="u2", ordinal=2, is_group=False,
        origin="scene_analysis", key="k2", period="前世",
    )
    assert conn.execute("SELECT display_name_zh FROM characters WHERE id=?", (cid_mom,)).fetchone()[0] is None
    conn.execute(
        "INSERT INTO relations(book_id, a_id, b_id, relation_zh, a_is, b_is, kind, certainty, since_ordinal, "
        "fact_ids_json, reason, origin, created_at) VALUES ('b1', ?, ?, '前世母女', '母親', '女兒', 'identity', 'explicit', 2, '[]', 'r', 'llm', '2026-01-01')",
        (cid_mom, cid_past),
    )
    payload = build_naming_payload(conn, "b1", definitions=False)
    assert any(n["ja"] == "お母さん" and n["category"] == "character" for n in payload["names"])

    # Backfill from address_terms works when no glossary row exists
    conn.execute(
        "INSERT INTO address_terms(book_id, speaker_id, addressee_id, form_ja, form_zh, uses, origin, "
        "certainty, first_ordinal, created_at, updated_at) VALUES ('b1', ?, ?, 'お母さん', '媽媽', 2, 'llm', 'explicit', 2, '2026-01-01', '2026-01-01')",
        (cid_past, cid_mom),
    )
    assert backfill_character_zh(conn, "b1") == 1
    assert conn.execute("SELECT display_name_zh FROM characters WHERE id=?", (cid_mom,)).fetchone()[0] == "媽媽"
    conn.close()


def test_memory_update_skips_surname_component_character_card(tmp_path: Path):
    conn = _setup_db(tmp_path)
    repo.upsert_character(
        conn, "b1", "クリス・ヴァイス", name_zh="克莉絲·維斯", aliases=[], unit_id="u2", ordinal=2, origin="scene_analysis"
    )
    scene = conn.execute("SELECT * FROM scenes WHERE id='s1'").fetchone()
    parsed = MemoryUpdateOutput(
        scene_summary="介紹維斯家。",
        facts=[],
        glossary_candidates=[
            GlossaryCandidate(
                source_term="ヴァイス", target_term="維斯", category="character", evidence_unit_ids=["u3"]
            )
        ],
        prop_states=[],
    )
    apply_memory_update(conn, "b1", scene, parsed)
    names = [r[0] for r in conn.execute("SELECT canonical_name FROM characters WHERE book_id='b1'").fetchall()]
    assert "クリス・ヴァイス" in names
    assert "ヴァイス" not in names
    # Glossary still records the surname rendering
    assert conn.execute("SELECT target_term FROM glossary WHERE book_id='b1' AND source_term='ヴァイス'").fetchone()[0] == "維斯"
    conn.close()


def test_missing_zh_character_card_survives_max_names_cap(tmp_path: Path):
    from ncte.analysis.naming import MAX_NAMES

    conn = _setup_db(tmp_path)
    # Create > MAX_NAMES glossary entries that all occur repeatedly in text
    big_text = " ".join(f"用語{i:03d}" for i in range(MAX_NAMES + 5))
    conn.execute(
        "INSERT INTO units(id, book_id, resource_id, resource_href, spine_index, ordinal, xpath, kind, source_text, "
        "plain_text, inline_map_json, ruby_count, translatable, source_hash, scene_id) "
        "VALUES ('u4', 'b1', 'r1', 'ch1.xhtml', 0, 4, '/p[4]', 'text', ?, ?, '{}', 0, 1, 'h4', 's1'), "
        "('u5', 'b1', 'r1', 'ch1.xhtml', 0, 5, '/p[5]', 'text', ?, ?, '{}', 0, 1, 'h5', 's1')",
        (big_text, big_text, big_text, big_text),
    )
    for i in range(MAX_NAMES + 5):
        term = f"用語{i:03d}"
        repo.ensure_glossary(conn, "b1", term, f"名詞{i:03d}", category="term", origin="memory_update", first_unit_id="u4")

    cid_other, _ = repo.upsert_character(
        conn, "b1", "星野ミナ", name_zh="星野米娜", aliases=[], unit_id="u1", ordinal=1, origin="scene_analysis"
    )
    cid_mom, _ = repo.unconfirmed_card(
        conn, "b1", "実の母親", aliases=[], may_be=[], unit_id="u2", ordinal=2, is_group=False,
        origin="scene_analysis", key="k_mom", period="前世",
    )
    conn.execute(
        "INSERT INTO relations(book_id, a_id, b_id, relation_zh, a_is, b_is, kind, certainty, since_ordinal, "
        "fact_ids_json, reason, origin, created_at) VALUES ('b1', ?, ?, '前世母女', '母親', '女兒', 'identity', 'explicit', 2, '[]', 'r', 'llm', '2026-01-01')",
        (cid_mom, cid_other),
    )
    payload = build_naming_payload(conn, "b1", definitions=False)
    assert len(payload["names"]) <= MAX_NAMES
    assert any(n["ja"] == "実の母親" and n["category"] == "character" for n in payload["names"])
    conn.close()


def test_relations_apply_collapses_zero_line_descriptive_same_person(tmp_path: Path):
    from ncte.analysis import relations

    conn = _setup_db(tmp_path)
    # 0-utterance descriptive card introduced at ordinal 1
    cid_desc, _ = repo.upsert_character(
        conn, "b1", "流れるような黒髪の女性", name_zh="飄逸黑髮的女性", aliases=[],
        unit_id="u1", ordinal=1, origin="scene_analysis",
    )
    # Named card revealed at ordinal 2
    cid_real, _ = repo.upsert_character(
        conn, "b1", "クリス・ヴァイス", name_zh="克莉絲·維斯", aliases=[],
        unit_id="u2", ordinal=2, origin="scene_analysis",
    )
    # Active dual-identity card WITH spoken lines must NOT be auto-merged
    cid_active, _ = repo.upsert_character(
        conn, "b1", "仮面を付けた青年", name_zh="戴面具的青年", aliases=[],
        unit_id="u1", ordinal=1, origin="scene_analysis",
    )
    cid_real2, _ = repo.upsert_character(
        conn, "b1", "カイル・ナイト", name_zh="凱爾·奈特", aliases=[],
        unit_id="u2", ordinal=2, origin="scene_analysis",
    )
    conn.execute(
        "INSERT INTO utterances(id, book_id, unit_id, scene_id, quote_index, quote_start, quote_end, quote_text, "
        "speaker_id_nullable, status, resolution_source, updated_at) "
        "VALUES ('q1', 'b1', 'u1', 's1', 0, 0, 4, '「ほう」', ?, 'explicit', 'scene_analysis', '2026-01-01')",
        (cid_active,),
    )
    # Create explicit same_person links via relation_notes + relations.apply
    for a, b in ((cid_desc, cid_real), (cid_active, cid_real2)):
        conn.execute(
            "INSERT INTO relation_notes(book_id, scene_id, a_id, b_id, relation_zh, a_is, b_is, kind, "
            "evidence_unit_ids_json, evidence_quote, first_ordinal, created_at) "
            "VALUES ('b1', 's1', ?, ?, '同一人', '初登場', '本名', 'same_person', '[\"u2\"]', '彼女の名は', 2, '2026-01-01')",
            (a, b),
        )
    ev = {
        "n1": ("note", 1, 2),
        "n2": ("note", 2, 2),
    }
    lk = {
        "_chars": {"c1": cid_desc, "c2": cid_real, "c3": cid_active, "c4": cid_real2},
        "_ev": ev,
        "_allowed": {"p1": {"n1"}, "p2": {"n2"}},
        "_pairs": {"p1": (cid_desc, cid_real), "p2": (cid_active, cid_real2)},
    }
    parsed = relations.RelationsOutput.model_validate({
        "relations": [
            {"a": "c1", "b": "c2", "relation": "同一人", "a_is": "初登場", "b_is": "本名",
             "kind": "same_person", "certainty": "explicit", "facts": ["n1"], "known_from": "n1", "reason": "r"},
            {"a": "c3", "b": "c4", "relation": "同一人", "a_is": "別身份", "b_is": "本名",
             "kind": "same_person", "certainty": "explicit", "facts": ["n2"], "known_from": "n2", "reason": "r"},
        ]
    })
    stats: dict[str, int] = {}
    relations.apply(conn, "b1", [(parsed, lk)], stats=stats)

    assert stats.get("same_person_merged") == 1
    remaining = {r[0] for r in conn.execute("SELECT id FROM characters WHERE book_id='b1'").fetchall()}
    assert cid_desc not in remaining and cid_real in remaining
    # Self-loop removed
    assert conn.execute("SELECT COUNT(*) FROM relations WHERE a_id=b_id").fetchone()[0] == 0
    # Spoiler safety: before reveal (ordinal 1), real name is NOT exposed
    row_real = conn.execute("SELECT * FROM characters WHERE id=?", (cid_real,)).fetchone()
    early = character_view(conn, "b1", row_real, 1)
    assert early is not None and early["name_ja"] == "流れるような黒髪の女性"
    assert "クリス・ヴァイス" not in early["aliases_ja"]
    # Active dual-persona card remains separate
    assert cid_active in remaining and cid_real2 in remaining
    conn.close()


def test_build_relations_hides_unrelated_nameless_extras_by_default(tmp_path: Path):
    from ncte.reports.codex import build_relations

    conn = _setup_db(tmp_path)
    conn.execute(
        "INSERT INTO units(id, book_id, resource_id, resource_href, spine_index, ordinal, xpath, kind, source_text, "
        "plain_text, inline_map_json, ruby_count, translatable, source_hash, scene_id) "
        "VALUES ('u4', 'b1', 'r1', 'ch1.xhtml', 0, 4, '/p[4]', 'text', "
        "'星野ミナとリリア・ヴァイスとすれ違った騎士と兵士たちと貴族たちがいた。', "
        "'星野ミナとリリア・ヴァイスとすれ違った騎士と兵士たちと貴族たちがいた。', '{}', 0, 1, 'h4', 's1')"
    )
    cid_main, _ = repo.upsert_character(conn, "b1", "星野ミナ", name_zh="星野米娜", aliases=[], unit_id="u4", ordinal=4, origin="scene_analysis")
    cid_iso, _ = repo.upsert_character(conn, "b1", "リリア・ヴァイス", name_zh="莉莉亞·維斯", aliases=[], unit_id="u4", ordinal=4, origin="scene_analysis")
    cid_extra, _ = repo.upsert_character(conn, "b1", "すれ違った騎士", name_zh="擦身而過的騎士", aliases=[], unit_id="u4", ordinal=4, origin="scene_analysis")
    cid_crowd, _ = repo.upsert_character(conn, "b1", "兵士たち", name_zh="士兵們", aliases=[], unit_id="u4", ordinal=4, origin="scene_analysis")
    cid_rel_extra, _ = repo.upsert_character(conn, "b1", "貴族たち", name_zh="貴族們", aliases=[], unit_id="u4", ordinal=4, origin="scene_analysis")
    conn.execute(
        "INSERT INTO relations(book_id, a_id, b_id, relation_zh, a_is, b_is, kind, certainty, since_ordinal, "
        "fact_ids_json, reason, origin, created_at) VALUES ('b1', ?, ?, '同場', 'A', 'B', 'identity', 'explicit', 4, '[]', 'r', 'llm', '2026-01-01')",
        (cid_main, cid_rel_extra),
    )

    rel_default = build_relations(conn, "b1", min_shared_scenes=1)
    ids_default = {n["id"] for n in rel_default["nodes"]}
    assert cid_main in ids_default
    assert cid_iso in ids_default          # named isolated character is KEPT
    assert cid_rel_extra in ids_default    # extra participating in a relation is KEPT
    assert cid_extra not in ids_default    # nameless unrelated extra is HIDDEN
    assert cid_crowd not in ids_default    # generic crowd with no relations is HIDDEN
    assert rel_default["hidden_extras"] == 2

    rel_all = build_relations(conn, "b1", min_shared_scenes=1, include_extras=True)
    ids_all = {n["id"] for n in rel_all["nodes"]}
    assert {cid_extra, cid_crowd} <= ids_all
    assert rel_all["hidden_extras"] == 0
    conn.close()


def test_relations_apply_retires_superseded_group_relation(tmp_path: Path):
    from ncte.analysis import relations
    from ncte.reports.codex import build_relations

    conn = _setup_db(tmp_path)
    conn.execute(
        "INSERT INTO units(id, book_id, resource_id, resource_href, spine_index, ordinal, xpath, kind, source_text, "
        "plain_text, inline_map_json, ruby_count, translatable, source_hash, scene_id) "
        "VALUES ('u10', 'b1', 'r1', 'ch1.xhtml', 0, 10, '/p[10]', 'text', '領主と従者たち。', '領主と従者たち。', '{}', 0, 1, 'h10', 's1'), "
        "('u20', 'b1', 'r1', 'ch1.xhtml', 0, 20, '/p[20]', 'text', 'ケンとタロウ。', 'ケンとタロウ。', '{}', 0, 1, 'h20', 's1')"
    )
    cid_boss, _ = repo.upsert_character(conn, "b1", "領主", name_zh="領主", aliases=[], unit_id="u10", ordinal=10, origin="scene_analysis")
    cid_grp, _ = repo.upsert_character(conn, "b1", "従者たち", name_zh="隨從們", aliases=[], unit_id="u10", ordinal=10, origin="scene_analysis")
    conn.execute("UPDATE characters SET is_group=1 WHERE id=?", (cid_grp,))
    cid_m1, _ = repo.upsert_character(conn, "b1", "ケン", name_zh="肯", aliases=[], unit_id="u20", ordinal=20, origin="scene_analysis")
    cid_m2, _ = repo.upsert_character(conn, "b1", "タロウ", name_zh="太郎", aliases=[], unit_id="u20", ordinal=20, origin="scene_analysis")
    for m in (cid_m1, cid_m2):
        conn.execute(
            "INSERT INTO group_members(group_id, member_id, book_id, reason, created_at) VALUES (?,?,?,?,?)",
            (cid_grp, m, "b1", "ev", "2026-01-01"),
        )
    for a, b, ord_ in ((cid_boss, cid_grp, 10), (cid_boss, cid_m1, 20), (cid_boss, cid_m2, 20)):
        conn.execute(
            "INSERT INTO relation_notes(book_id, scene_id, a_id, b_id, relation_zh, a_is, b_is, kind, "
            "evidence_unit_ids_json, evidence_quote, first_ordinal, created_at) "
            "VALUES ('b1', 's1', ?, ?, '主從', '主人', '隨從', 'identity', '[\"u10\"]', '領主と', ?, '2026-01-01')",
            (a, b, ord_),
        )

    # First: only 1 of 2 members has an individual relation -> group relation MUST stay active
    lk_partial = {
        "_chars": {"c0": cid_boss, "cg": cid_grp, "c1": cid_m1, "c2": cid_m2},
        "_ev": {"n1": ("note", 1, 10), "n2": ("note", 2, 20), "n3": ("note", 3, 20)},
        "_allowed": {"p1": {"n1"}, "p2": {"n2"}},
        "_pairs": {"p1": (cid_boss, cid_grp), "p2": (cid_boss, cid_m1)},
    }
    parsed_partial = relations.RelationsOutput.model_validate({
        "relations": [
            {"a": "c0", "b": "cg", "relation": "主從", "a_is": "主人", "b_is": "隨從",
             "kind": "identity", "certainty": "explicit", "facts": ["n1"], "known_from": "n1", "reason": "r"},
            {"a": "c0", "b": "c1", "relation": "主從", "a_is": "主人", "b_is": "隨從",
             "kind": "identity", "certainty": "explicit", "facts": ["n2"], "known_from": "n2", "reason": "r"},
        ]
    })
    stats_p: dict[str, int] = {}
    relations.apply(conn, "b1", [(parsed_partial, lk_partial)], stats=stats_p)
    assert not stats_p.get("group_relations_retired")
    assert conn.execute("SELECT until_ordinal FROM relations WHERE b_id=?", (cid_grp,)).fetchone()[0] is None

    # Second: BOTH members have individual relations -> group relation ends at ordinal 20 (spoiler-free before 20)
    lk_full = {
        "_chars": {"c0": cid_boss, "cg": cid_grp, "c1": cid_m1, "c2": cid_m2},
        "_ev": {"n1": ("note", 1, 10), "n2": ("note", 2, 20), "n3": ("note", 3, 20)},
        "_allowed": {"p1": {"n1"}, "p2": {"n2"}, "p3": {"n3"}},
        "_pairs": {"p1": (cid_boss, cid_grp), "p2": (cid_boss, cid_m1), "p3": (cid_boss, cid_m2)},
    }
    parsed_full = relations.RelationsOutput.model_validate({
        "relations": [
            *parsed_partial.model_dump()["relations"],
            {"a": "c0", "b": "c2", "relation": "主從", "a_is": "主人", "b_is": "隨從",
             "kind": "identity", "certainty": "explicit", "facts": ["n3"], "known_from": "n3", "reason": "r"},
        ]
    })
    stats_f: dict[str, int] = {}
    relations.apply(conn, "b1", [(parsed_full, lk_full)], stats=stats_f)
    assert stats_f.get("group_relations_retired") == 1
    assert conn.execute("SELECT until_ordinal FROM relations WHERE b_id=?", (cid_grp,)).fetchone()[0] == 20
    # Spoiler-free check: still visible at 15, retired at 25
    assert any(r["b_id"] == cid_grp for r in relations.visible(conn, "b1", 15))
    assert not any(r["b_id"] == cid_grp for r in relations.visible(conn, "b1", 25))
    # Full-book build_relations hides the now-redundant group node automatically
    rel_map = build_relations(conn, "b1", min_shared_scenes=1)
    assert cid_grp not in {n["id"] for n in rel_map["nodes"]}
    assert {cid_boss, cid_m1, cid_m2} <= {n["id"] for n in rel_map["nodes"]}
    conn.close()
