"""Who is who, across scenes and volumes (ADR-121): two cards become one only where the book has said so by then, a
card takes a name only when the model labelled the word as one, and a later volume's checks know the people of the
earlier ones."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from ncte.analysis import gender_gaps, house_style, proofread, relations, verify
from ncte.analysis.memory_update import apply_memory_update
from ncte.analysis.naming import promote_descriptive_cards
from ncte.analysis.scene import _relations_so_far
from ncte.llm.schemas import GlossaryCandidate, HouseStyleOutput, MemoryUpdateOutput
from ncte.memory import entities
from ncte.memory import repository as repo
from ncte.memory import visibility as vis
from ncte.memory.db import connect, migrate
from ncte.memory.style import SeriesStyle, load_style, save_style, style_payload
from ncte.qa.rules import term_in_text
from ncte.reports.codex import build_relations

T = "2026-01-01"


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = connect(tmp_path / "ncte.db")
    migrate(c)
    c.execute("INSERT INTO series(id, title, slug, created_at) VALUES ('sr', 'S', 's', ?)", (T,))
    for v in (1, 2):
        c.execute("INSERT INTO books(id, source_path, stored_path, sha256, title, import_time, series_id, volume_index) "
                  "VALUES (?,?,?,?,?,?,'sr',?)", (f"b{v}", f"v{v}", f"v{v}", f"h{v}", f"Vol {v}", T, float(v)))
        c.execute("INSERT INTO resources(id, book_id, href, media_type, manifest_id, sha256, size) VALUES "
                  "(?,?,'ch1.xhtml','application/xhtml+xml','ch1',?,1)", (f"r{v}", f"b{v}", f"hr{v}"))
        c.execute("INSERT INTO scenes(book_id, id, seq, spine_index, start_unit_id, end_unit_id, start_ordinal, "
                  "end_ordinal, break_reason, state_json, version) VALUES (?,?,1,0,?,?,1,50,'chapter','{}',1)",
                  (f"b{v}", f"s{v}", f"b{v}u1", f"b{v}u50"))
    for v in (1, 2):
        for o in (1, 2, 3, 5, 10, 20, 30, 40, 50):
            unit(c, v, o, "本文。")
    return c


def unit(conn: sqlite3.Connection, v: int, o: int, text: str) -> str:
    uid = f"b{v}u{o}"
    conn.execute("INSERT OR REPLACE INTO units(id, book_id, resource_id, resource_href, spine_index, ordinal, xpath, kind, "
                 "source_text, plain_text, inline_map_json, ruby_count, translatable, source_hash, scene_id) VALUES "
                 "(?,?,?,'ch1.xhtml',0,?,?,'text',?,?,'{}',0,1,?,?)",
                 (uid, f"b{v}", f"r{v}", o, f"/p[{o}]", text, text, f"h{uid}{len(text)}", f"s{v}"))
    return uid


def card(conn: sqlite3.Connection, v: int, o: int, ja: str, zh: str = "", aliases: tuple[str, ...] = (),
         kind: str = "name") -> str:
    """``kind``: what the reading said the words are (``name_kind``)."""
    cid = repo.upsert_character(conn, f"b{v}", ja, name_zh=zh or ja, aliases=list(aliases), unit_id=f"b{v}u{o}",
                                ordinal=o, origin="scene_analysis")[0]
    conn.execute("UPDATE characters SET name_kind=? WHERE id=?", (kind, cid))
    return cid


def line(conn: sqlite3.Connection, v: int, o: int, who: str | None, text: str = "「うん」", i: int = 0) -> None:
    conn.execute("INSERT INTO utterances(id, book_id, unit_id, scene_id, quote_index, quote_start, quote_end, quote_text, "
                 "speaker_id_nullable, status, resolution_source, updated_at) VALUES (?,?,?,?,?,0,1,?,?,'explicit','x',?)",
                 (f"q{v}-{o}-{i}", f"b{v}", f"b{v}u{o}", f"s{v}", i, text, who, T))


def relation(conn: sqlite3.Connection, v: int, a: str, b: str, zh: str, since: int, *, a_is: str = "", b_is: str = "",
             kind: str = "identity") -> None:
    conn.execute("INSERT INTO relations(book_id, a_id, b_id, relation_zh, a_is, b_is, kind, certainty, since_ordinal, "
                 "fact_ids_json, reason, origin, created_at) VALUES (?,?,?,?,?,?,?,'explicit',?,'[]','r','llm',?)",
                 (f"b{v}", a, b, zh, a_is or zh, b_is or zh, kind, since, T))


def note(conn: sqlite3.Connection, v: int, a: str, b: str, zh: str, o: int, *, a_is: str = "", b_is: str = "",
         kind: str = "identity") -> None:
    conn.execute("INSERT INTO relation_notes(book_id, scene_id, a_id, b_id, relation_zh, a_is, b_is, kind, "
                 "evidence_unit_ids_json, evidence_quote, first_ordinal, created_at) VALUES (?,?,?,?,?,?,?,?,'[]','q',?,?)",
                 (f"b{v}", f"s{v}", a, b, zh, a_is or zh, b_is or zh, kind, o, T))


def cards(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT id FROM characters")}


# ------------------------------------------------------------------ one person or two

def collapse(conn: sqlite3.Connection, book: str = "b1") -> dict[str, int]:
    stats: dict[str, int] = {}
    relations._collapse_descriptive_same_person(conn, book, stats)
    return stats


def test_an_identity_revealed_after_both_were_seen_stays_two_cards_until_then(conn):
    hood = card(conn, 1, 2, "フードを被った謎の男", "戴兜帽的神祕男子", kind="description")
    knight = card(conn, 1, 5, "カイル・ナイト", "凱爾·奈特")
    relation(conn, 1, hood, knight, "同一人", 40, kind="same_person")
    assert not collapse(conn)
    assert {hood, knight} <= cards(conn)
    assert not vis.visible_relations(conn, "b1", 10) and vis.visible_relations(conn, "b1", 45)  # told from the reveal on


def test_an_identity_given_where_the_later_card_appears_is_one_card(conn):
    hood = card(conn, 1, 2, "フードを被った謎の男", kind="description")
    knight = card(conn, 1, 5, "カイル・ナイト")
    relation(conn, 1, hood, knight, "同一人", 5, kind="same_person")
    assert collapse(conn) == {"same_person_merged": 1}
    assert hood not in cards(conn) and knight in cards(conn)


def test_a_reveal_in_the_second_volume_does_not_join_two_cards_of_the_first(conn):
    hood = card(conn, 1, 2, "フードを被った謎の男", kind="description")
    knight = card(conn, 1, 5, "カイル・ナイト")
    relation(conn, 2, hood, knight, "同一人", 1, kind="same_person")
    assert not collapse(conn, "b2") and {hood, knight} <= cards(conn)


def test_cards_of_two_genders_or_with_another_relation_are_not_joined(conn):
    a, b = card(conn, 1, 2, "黒髪の若い女性", kind="description"), card(conn, 1, 5, "カイル・ナイト")
    repo.set_gender(conn, "b1", a, "female", ordinal=2, quote="女性", origin="llm")
    repo.set_gender(conn, "b1", b, "male", ordinal=5, quote="彼", origin="llm")
    relation(conn, 1, a, b, "同一人", 5, kind="same_person")
    c, d = card(conn, 1, 2, "背の高い白髪の老人"), card(conn, 1, 5, "ガルド・ヴェルナー")
    relation(conn, 1, c, d, "同一人", 5, kind="same_person")
    relation(conn, 1, c, d, "兄弟", 5)
    assert not collapse(conn) and {a, b, c, d} <= cards(conn)


def test_joining_two_cards_leaves_no_relation_of_someone_with_themself(conn):
    a, b = card(conn, 1, 2, "フードを被った謎の男", kind="description"), card(conn, 1, 5, "カイル・ナイト")
    relation(conn, 2, a, b, "同一人", 3, kind="same_person")
    repo.merge_characters(conn, b, a)
    assert conn.execute("SELECT COUNT(*) FROM relations WHERE a_id=b_id").fetchone()[0] == 0


def test_two_people_answered_not_to_be_one_are_not_reconciled(conn):
    a, b = card(conn, 1, 2, "カイル"), card(conn, 1, 5, "ナイト")
    for ja in ("カイル", "ナイト"):
        repo.ensure_glossary(conn, "b1", ja, ja, category="character", origin="t", first_unit_id=None)
    entities.merge_into(conn, "b1", "ナイト", "カイル", "alias", None)
    conn.execute("UPDATE characters SET not_same_json=? WHERE id=?", (json.dumps([a]), b))
    assert entities.reconcile_characters(conn, "b1") == 0
    assert {a, b} <= cards(conn)


# ------------------------------------------------------------------ a description and a name

def test_a_word_the_memory_step_adds_does_not_rename_the_card(conn):
    who = card(conn, 1, 1, "黒髪の若い女性", "黑髮的年輕女性", kind="description")
    unit(conn, 1, 2, "組合長は頷いた。")
    scene = conn.execute("SELECT * FROM scenes WHERE id='s1'").fetchone()
    apply_memory_update(conn, "b1", scene, MemoryUpdateOutput(scene_summary="", facts=[], prop_states=[], glossary_candidates=[
        GlossaryCandidate(source_term="組合長", target_term="工會長", category="character", character_ref=who,
                          evidence_unit_ids=["b1u2"])]))
    row = conn.execute("SELECT * FROM characters WHERE id=?", (who,)).fetchone()
    assert row["canonical_name"] == "黒髪の若い女性" and "組合長" in json.loads(row["aliases_json"])


def test_naming_takes_only_a_word_labelled_as_the_full_name(conn):
    def named(ja: str, aliases: tuple[str, ...], full: tuple[str, ...] = ()) -> str:
        who = card(conn, 1, 1, ja, aliases=aliases, kind="description")
        for a in aliases:
            repo.ensure_glossary(conn, "b1", a, "譯" + a, category="character", origin="t", first_unit_id=None)
        for a in full:
            conn.execute("UPDATE glossary SET form_type='full' WHERE source_term=?", (a,))
        promote_descriptive_cards(conn, "b1")
        return str(conn.execute("SELECT canonical_name FROM characters WHERE id=?", (who,)).fetchone()[0])

    assert named("黒髪の若い女性", ("白銀の魔導師団長", "アルマ")) == "黒髪の若い女性"  # no label tells which is a name
    assert named("赤髪の若い女性", ("紅蓮の魔導師団長", "ベルタ"), full=("ベルタ",)) == "ベルタ"
    assert named("金髪の若い女性", ("クララ・ノイン", "ノイン")) == "クララ・ノイン"
    assert named("銀髪の若い女性", ("ドーラ・エルン", "ドーラ・フェム")) == "銀髪の若い女性"  # two: not for the program


@pytest.mark.parametrize("how", ["name", "alias", "shared"])
def test_a_name_another_card_of_the_series_has_is_not_taken(conn, how):
    other = card(conn, 1, 1, "アルマ・カノス" if how == "name" else "学院長", aliases=() if how == "name" else ("アルマ・カノス",))
    who = card(conn, 2, 1, "黒髪の若い女性", aliases=("アルマ・カノス",) if how != "shared" else (), kind="description")
    if how == "shared":
        conn.execute("UPDATE characters SET aliases_json='[]' WHERE id=?", (other,))
        for ja in ("アルマ・カノス", "学院長"):
            repo.ensure_glossary(conn, "b1", ja, ja, category="character", origin="t", first_unit_id=None)
        assert entities.add_sense(conn, "b1", "アルマ・カノス", "学院長", origin="t")
    assert not repo.promote_character_name(conn, "b2", who, "アルマ・カノス")


def test_a_component_of_a_known_name_leaves_a_record(conn):
    card(conn, 1, 1, "クリス・ヴァイス")
    unit(conn, 1, 3, "ヴァイスが笑った。")
    scene = conn.execute("SELECT * FROM scenes WHERE id='s1'").fetchone()
    apply_memory_update(conn, "b1", scene, MemoryUpdateOutput(scene_summary="", facts=[], prop_states=[], glossary_candidates=[
        GlossaryCandidate(source_term="ヴァイス", target_term="維斯", category="character", evidence_unit_ids=["b1u3"])]))
    assert "part of a known person's full name" in conn.execute("SELECT reason FROM memory_rejections").fetchone()[0]


# ------------------------------------------------------------------ relations so far, groups

def test_a_later_reading_does_not_hide_who_someone_is(conn):
    sis, bro, lover = card(conn, 1, 1, "ミナ", "米娜"), card(conn, 1, 1, "ケン", "健"), card(conn, 1, 1, "レン", "蓮")
    note(conn, 1, sis, bro, "兄妹", 2, a_is="妹妹", b_is="哥哥")
    note(conn, 1, sis, bro, "同學", 5)
    note(conn, 1, sis, lover, "在意", 5, kind="feeling")
    note(conn, 1, sis, lover, "戀慕", 10, kind="feeling")
    for i in range(7):
        note(conn, 1, sis, card(conn, 1, 1, f"人{i}"), "好感", 11 + i, kind="feeling")
    got = _relations_so_far(conn, "b1", 30)[sis]
    assert "健的妹妹" in got and "健的同學" in got and len(got) == 6  # who they are first, then the latest feelings
    assert "蓮的在意" not in got


def test_relations_so_far_never_use_a_name_revealed_later(conn):
    a = card(conn, 1, 1, "ミナ", "米娜")
    masked, b = card(conn, 1, 2, "覆面の男", "蒙面男子", kind="description"), card(conn, 1, 40, "カイル・ナイト", "凱爾·奈特")
    repo.ensure_glossary(conn, "b1", "覆面の男", "蒙面男子", category="character", origin="t", first_unit_id=None)
    repo.merge_characters(conn, b, masked)  # revealed at 40
    note(conn, 1, a, b, "主從", 3, a_is="主人", b_is="隨從")
    assert _relations_so_far(conn, "b1", 10)[a] == ["蒙面男子的主人"]
    assert _relations_so_far(conn, "b1", 45)[a] == ["凱爾·奈特的主人"]


def test_a_group_that_still_speaks_keeps_its_relation(conn):
    lord, group = card(conn, 1, 1, "領主", "領主"), card(conn, 1, 1, "従者たち", "隨從們")
    conn.execute("UPDATE characters SET is_group=1 WHERE id=?", (group,))
    who = [card(conn, 1, 20, "ケン", "肯"), card(conn, 1, 20, "タロウ", "太郎")]
    for m in who:
        conn.execute("INSERT INTO group_members(group_id, member_id, book_id, reason, created_at) VALUES (?,?,'b1','r',?)",
                     (group, m, T))
        relation(conn, 1, lord, m, "主從", 20, a_is="主人", b_is="隨從")
    relation(conn, 1, lord, group, "主從", 1, a_is="主人", b_is="隨從")
    unit(conn, 1, 20, "領主と従者たち、ケンとタロウ。")
    assert any(group in (r["a_id"], r["b_id"]) for r in vis.visible_relations(conn, "b1", 40))
    assert group not in {n["id"] for n in build_relations(conn, "b1", min_shared_scenes=1)["nodes"]}
    for i, o in enumerate((30, 40)):
        line(conn, 1, o, group, i=i)
    assert group in {n["id"] for n in build_relations(conn, "b1", min_shared_scenes=1)["nodes"]}


# ------------------------------------------------------------------ names cried out

@pytest.mark.parametrize(("term", "text", "is_name"), [
    ("カイル", "「カイルゥゥゥッ！」", True), ("リリア", "「リリアァァァ！」", True), ("アリス", "「アリスゥ～」", True),
    ("リリア", "「リリアアアア！」", True), ("ハリー", "「ハリーィィ！」", True), ("ミナト", "「ミナトォッ！」", True),
    ("カイル", "カイルゥゥス", False), ("マリ", "マリィが笑う", False), ("アリ", "アリアが笑う", False),
    ("リリ", "リリアが笑う", False), ("カイ", "カイルゥゥ！", False)])
def test_a_name_drawn_out_is_the_name(term, text, is_name):
    assert term_in_text(term, text) is is_name


# ------------------------------------------------------------------ house style, volume by volume

def styled(conn: sqlite3.Connection, book: str, rules: list[str], habits: dict[str, str], *, honorifics: str = "natural") -> SeriesStyle:
    house_style.apply(conn, book, HouseStyleOutput.model_validate({
        "honorifics": honorifics, "rules": rules,
        "habits": [{"ref": f"c{k}", "habit_ja": h, "render_zh": "譯"} for k, h in enumerate(habits.values(), 1)]}),
        {f"c{k}": c for k, c in enumerate(habits, 1)})
    return load_style(conn, book)


def test_reading_a_volume_again_replaces_only_what_it_set(conn):
    a, b = card(conn, 1, 1, "ミナ"), card(conn, 2, 1, "レン")
    styled(conn, "b1", ["一集的規則"], {a: "〜っす"}, honorifics="omit")
    st = styled(conn, "b2", ["二集的規則"], {b: "〜のじゃ"})
    assert st.rules == ["一集的規則", "二集的規則"] and set(st.voices) == {"ミナ", "レン"} and st.honorifics == "omit"
    st = styled(conn, "b2", ["二集改寫的規則"], {b: "〜ござる"})  # the second volume read again
    assert st.rules == ["一集的規則", "二集改寫的規則"] and "ござる" in st.voices["レン"] and "のじゃ" not in st.voices["レン"]
    st = styled(conn, "b1", ["一集改寫的規則"], {a: "〜っす"}, honorifics="explicit")  # the first one read again, last
    assert st.rules == ["一集改寫的規則", "二集改寫的規則"] and set(st.voices) == {"ミナ", "レン"}
    assert st.honorifics == "omit"  # what the other volume is translated with


def test_a_volume_read_again_is_shown_only_the_other_volumes_style(conn):
    a = card(conn, 1, 1, "ミナ")
    styled(conn, "b1", ["一集的規則"], {a: "〜っす"})
    assert "existing_style" not in house_style.request(conn, "b1")[0]
    styled(conn, "b2", ["二集的規則"], {})
    shown = house_style.request(conn, "b2")[0]["existing_style"]
    assert [r["rule"] for r in shown["rules"]] == ["一集的規則"] and set(shown["voices"]) == {"ミナ"}
    assert [r["rule"] for r in house_style.request(conn, "b1")[0]["existing_style"]["rules"]] == ["二集的規則"]


def test_a_way_of_speaking_follows_the_card_to_its_name(conn):
    who = card(conn, 1, 2, "黒髪の若い女性", "黑髮的年輕女性", aliases=("アルマ・カノス",), kind="description")
    repo.ensure_glossary(conn, "b1", "アルマ・カノス", "阿爾瑪·卡諾斯", category="character", origin="t", first_unit_id=None)
    styled(conn, "b1", [], {who: "〜っす"})
    assert promote_descriptive_cards(conn, "b1") == 1
    assert set(load_style(conn, "b1").voices) == {"アルマ・カノス"}
    named = card(conn, 1, 30, "クララ")
    repo.merge_characters(conn, named, who)  # a reveal joins them: the habits are the person's
    assert set(load_style(conn, "b1").voices) == {"クララ"}
    st = styled(conn, "b1", [], {named: "〜ござる"})
    assert set(st.voices) == {"クララ"} and "っす" not in st.voices["クララ"]


def test_habits_reach_a_scene_under_the_name_known_there():
    st = SeriesStyle(voices={"カイル・ナイト": "「〜っす」譯作「啦」"})
    got = style_payload(st, "覆面の男は頷いた。", {"覆面の男": "カイル・ナイト"})
    assert got is not None and got["voices"] == {"覆面の男": "「〜っす」譯作「啦」"}


def test_a_person_set_style_is_not_replaced(conn):
    save_style(conn, "b1", SeriesStyle(rules=["人定的規則"]))
    assert styled(conn, "b1", ["模型的規則"], {}).rules == ["人定的規則"]


# ------------------------------------------------------------------ the people of earlier volumes

def test_the_checks_of_a_later_volume_know_who_came_back(conn):
    a = card(conn, 1, 1, "ミナ", "米娜")
    repo.set_gender(conn, "b1", a, "female", ordinal=1, quote="少女", origin="llm")
    late = card(conn, 2, 40, "レン", "蓮")
    part = [{"ja": "「うん」", "_who": [a], "_at": 5}, {"ja": "レンが来た。", "_who": [], "_at": 10}]
    got = proofread.cast(conn, "b2", part)
    assert [(c["name"], c.get("gender")) for c in got] == [("米娜", "female")]
    assert late and not proofread.cast(conn, "b1", [{"ja": "レンが来た。", "_who": [], "_at": 10}])


def test_a_returning_person_without_a_gender_is_asked_about(conn):
    a = card(conn, 1, 30, "ミナ", "米娜")
    for i, o in enumerate((1, 2, 3)):
        line(conn, 2, o, a, i=i)
    got = gender_gaps.candidates(conn, "b2")
    assert [(c["id"], c["lines"]) for c in got] == [(a, 3)]
    assert not gender_gaps.candidates(conn, "b1")


def test_the_second_look_at_a_gender_is_asked_in_the_volume_it_was_read_in(conn):
    a = card(conn, 1, 1, "ミナ", "米娜")
    unit(conn, 2, 5, "ミナの柔らかな声。")
    repo.set_gender(conn, "b2", a, "female", ordinal=5, quote="柔らかな声", origin="llm", certainty="inferred")
    assert not [i for i in verify.collect(conn, "b1") if i["kind"] == "gender"]
    assert [i["evidence_paragraph"] for i in verify.collect(conn, "b2") if i["kind"] == "gender"]


def test_an_unnamed_narrator_may_be_the_narrator_of_an_earlier_volume(conn):
    hero = card(conn, 1, 1, "カイ", "凱")
    conn.execute("UPDATE characters SET is_narrator=1 WHERE id=?", (hero,))
    later = card(conn, 2, 40, "ノア")
    for i, o in enumerate((1, 2, 3)):
        line(conn, 2, o, later, i=i)
    who = card(conn, 2, 1, "（敘述者）")
    conn.execute("UPDATE characters SET is_narrator=1 WHERE id=?", (who,))
    names = {hero: "カイ", later: "ノア", who: "（敘述者）"}
    asked = verify.narrator_items(conn, "b2", names)
    assert set(asked[0]["candidates"]) == {hero, later}



def test_a_gender_first_only_suggested_is_not_lost_when_a_later_scene_states_it(conn):
    """Her own guess early, the text itself six hundred paragraphs on: she was unknown again in between, and was
    called 你 (ADR-125)."""
    from ncte.memory.repository import gender_stated, gender_view, set_gender
    from ncte.series import pos

    cid, book = card(conn, 1, 1, "ミナ", "米娜"), "b1"

    def at(o: int):
        return gender_view(conn, cid, pos(conn, book, o)), gender_stated(conn, cid, pos(conn, book, o))

    def told(gender, ordinal, certainty):
        set_gender(conn, book, cid, gender, ordinal=ordinal, quote="q", origin="llm", certainty=certainty)

    conn.execute("DELETE FROM character_gender")
    told("female", 5, "inferred")
    assert at(4) == (None, None) and at(5) == (("female", "inferred"), None)  # a guess alone is no ground for a check
    told("female", 60, "explicit")
    assert at(4) == (None, None) and at(5) == (("female", "inferred"), "female") and at(60)[0] == ("female", "explicit")
    told("female", 3, "explicit")  # stated before it was suggested
    assert at(3) == (("female", "explicit"), "female")
    # chapters are read side by side: the later one may answer first
    conn.execute("DELETE FROM character_gender")
    told("female", 60, "explicit")
    told("female", 5, "inferred")
    told("female", 9, "inferred")
    assert at(5)[0] == ("female", "inferred") and at(4)[0] is None
    # a guess the source contradicts is dropped, wherever it came from
    conn.execute("DELETE FROM character_gender")
    told("male", 5, "inferred")
    told("female", 60, "explicit")
    told("male", 4, "inferred")
    assert at(5) == (None, None) and at(60)[0] == ("female", "explicit")


def test_a_line_said_to_someone_whose_gender_is_only_suggested_so_far_is_checked_once_the_book_states_it(conn):
    from ncte.qa import second_person

    she, he = card(conn, 1, 1, "ミナ", "米娜"), card(conn, 1, 1, "黒豹", "黑豹")
    for o in (3, 10):
        line(conn, 1, o, he)
        conn.execute("UPDATE utterances SET addressee_ids_json=?, addressee_status='inferred' WHERE unit_id=?",
                     (json.dumps([she]), f"b1u{o}"))
    repo.set_gender(conn, "b1", she, "female", ordinal=5, quote="女の子だと思う", origin="llm", certainty="inferred")

    def found(o: int):
        return second_person.check(conn, "b1", conn.execute("SELECT * FROM units WHERE id=?", (f"b1u{o}",)).fetchone(),
                                   "『我就養著你吧。』")

    assert found(10) is None  # nothing states it yet
    repo.set_gender(conn, "b1", she, "female", ordinal=40, quote="q", origin="llm", certainty="explicit")
    ev = found(10) or ""  # the words it was read from go with the flag: the model's check decides whether they tell
    from ncte.translation.review import _addressees

    assert _addressees(conn, "b1u10")[0]["gender"] == "female (first told by 「女の子だと思う」, stated later in the book)"
    assert "「女の子だと思う」" in ev and "你 should be 妳" in ev and found(3) is None  # before any sign: left alone
