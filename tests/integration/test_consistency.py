"""One thing, one name over the whole book (ADR-131): the recurring words the scenes rendered differently (found by
counting strings) go to the model, which says which are one thing, the name to keep and the places to change; those
paragraphs go back to the translator, each fix checked against the source."""

import json

import pytest

from ncte.analysis import consistency as cs
from ncte.llm.fake import FakeLLM, default_translate
from ncte.llm.schemas import ConsistencyOutput

from ..helpers import run_book
from ..scripted import RESPONDERS

SAME, OTHER = "那件太空衣亮了", "她的太空服亮了"


@pytest.fixture
def book(conn, cfg, fixtures):
    """A translated book whose paragraphs are replaced: 宇宙服 in six over two scenes, two of them with another name;
    ネット in four, a net in two and the internet in two."""
    cfg.context.consistency = False
    book, _, _ = run_book(conn, cfg, fixtures["basic"], FakeLLM(responders=RESPONDERS), mode="context")
    cfg.context.consistency = True
    rows = conn.execute("SELECT u.id, u.scene_id FROM units u WHERE u.book_id=? AND u.translatable=1 AND u.kind='text' "
                        "AND u.spine_index IS NOT NULL ORDER BY u.ordinal", (book.id,)).fetchall()
    scenes = list(dict.fromkeys(r["scene_id"] for r in rows))
    assert len(scenes) >= 2 and len(rows) >= 12
    texts = [("宇宙服が光った", SAME), ("宇宙服が光った", SAME), ("宇宙服が光った", OTHER), ("ネットを張る", "掛上網子"),
             ("ネットが破れた", "網子破了"), ("ネットで調べる", "上網查一下")]
    ids = {}
    for scene in scenes[:2]:
        mine = [r["id"] for r in rows if r["scene_id"] == scene]
        for k, (uid, (ja, zh)) in enumerate(zip(mine, texts, strict=False)):
            conn.execute("UPDATE units SET plain_text=? WHERE id=?", (ja, uid))
            conn.execute("UPDATE translations SET text=? WHERE unit_id=?", (zh, uid))
            ids[scenes.index(scene), k] = uid
    assert len(ids) == 12
    return book, ids


def _word(words, ja):
    return next(w for w in words if w["ja"] == ja)


def _answer(ref, use, change, variants=("太空衣", "太空服")):
    return ConsistencyOutput.model_validate({"words": [{"ref": ref, "variants": list(variants), "use": use,
                                                        "change": change, "reason": "同一件衣服"}]})


def test_the_places_without_the_usual_chinese_are_listed(conn, book):
    b, ids = book
    w = _word(cs.collect(conn, b.id), "宇宙服")
    assert w["count"] == 6 and {p["unit_id"] for p in w["other"]} == {ids[0, 2], ids[1, 2]}
    [(payload, lk)] = cs.requests(conn, b.id, [w])
    places = payload["words"][0]["places"]
    assert len(places) == 2 + cs.SHOWN_SAME and all("宇宙服" in p["ja"] and "太空" in p["zh"] for p in places)
    assert set(lk["_places"]) == {p["ref"] for p in places}


def test_a_place_is_changed_only_where_the_other_name_is(conn, book):
    b, ids = book
    [(payload, lk)] = cs.requests(conn, b.id, [_word(cs.collect(conn, b.id), "宇宙服")])
    refs = {lk["_places"][p["ref"]][1]["unit_id"]: p["ref"] for p in payload["words"][0]["places"]}
    everything = list(refs.values())  # the places that have the name already are named too: nothing to change there
    stats, [w] = cs.apply(conn, b.id, [(_answer("w1", "太空衣", everything), lk)])
    assert {h["unit_id"] for h in w["hits"]} == {ids[0, 2], ids[1, 2]} and stats["words_named"] == 1
    # every place is that one thing: the name goes to the term list
    g = conn.execute("SELECT * FROM glossary WHERE book_id=? AND source_term='宇宙服'", (b.id,)).fetchone()
    assert g["target_term"] == "太空衣" and not g["verified"] and g["note"].startswith(cs.NOTE) and stats["glossary"] == 1


def test_a_word_that_is_also_another_thing_stays_out_of_the_term_list(conn, book):
    b, ids = book
    conn.execute("UPDATE translations SET text='掛上球網' WHERE unit_id=?", (ids[1, 3],))
    conn.execute("UPDATE translations SET text='球網破了' WHERE unit_id=?", (ids[1, 4],))
    w = _word(cs.collect(conn, b.id), "ネット")
    [(_, lk)] = cs.requests(conn, b.id, [w])
    ref = next(r for r, (_, p) in lk["_places"].items() if p["unit_id"] == ids[1, 3])
    _, [got] = cs.apply(conn, b.id, [(_answer("w1", "網子", [ref], ("網子", "球網")), lk)])
    assert {h["unit_id"] for h in got["hits"]} == {ids[1, 3]}  # the place left as it is is not touched
    assert not conn.execute("SELECT 1 FROM glossary WHERE source_term='ネット'").fetchone()


def test_places_not_shown_go_with_those_shown_only_when_none_of_them_was_left(conn, book, monkeypatch):
    b, ids = book
    monkeypatch.setattr(cs, "SHOWN_OTHER", 2)
    for k in (0, 1):
        conn.execute("UPDATE translations SET text=? WHERE unit_id=?", (OTHER, ids[1, k]))
    w = _word(cs.collect(conn, b.id), "宇宙服")
    w = {**w, "same": [p for p in [*w["same"], *w["other"]] if "太空衣" in p["zh"]],
         "other": [p for p in [*w["same"], *w["other"]] if "太空服" in p["zh"]]}
    assert len(w["other"]) == 4
    [(_, lk)] = cs.requests(conn, b.id, [w])
    shown = [r for r, (_, p) in lk["_places"].items() if "太空服" in p["zh"]]
    assert len(shown) == 2
    _, [got] = cs.apply(conn, b.id, [(_answer("w1", "太空衣", shown), lk)])
    assert len(got["hits"]) == 4
    _, [got] = cs.apply(conn, b.id, [(_answer("w1", "太空衣", shown[:1]), lk)])
    assert len(got["hits"]) == 1


def test_what_the_text_does_not_bear_out_is_not_kept(conn, book):
    b, _ = book
    w = _word(cs.collect(conn, b.id), "宇宙服")
    [(_, lk)] = cs.requests(conn, b.id, [w])
    refs = list(lk["_places"])
    for bad in (_answer("w9", "太空衣", refs), _answer("w1", "", refs), _answer("w1", "太空衣", refs, ("太空衣",)),
                _answer("w1", "太空衣", refs, ("太空衣", "潛水服")), _answer("w1", "太空衣", ["p99"], ("太空衣", "潛水服"))):
        stats, got = cs.apply(conn, b.id, [(bad, lk)])
        assert not got and stats["rejected"] == 1
    fixed = {**w, "fixed": True, "listed": "太空服"}  # a person's rendering: the one to keep, whatever the answer says
    [(payload, lk)] = cs.requests(conn, b.id, [fixed])
    assert payload["words"][0]["fixed"] is True and payload["words"][0]["listed"] == "太空服"
    stats, [got] = cs.apply(conn, b.id, [(_answer("w1", "太空衣", list(lk["_places"])), lk)])
    assert got["use"] == "太空服" and all("太空衣" in h["zh"] for h in got["hits"]) and not stats["glossary"]


def test_names_of_people_and_words_said_alike_are_not_asked(conn, book):
    b, ids = book
    for k in (2,):
        for s in (0, 1):
            conn.execute("UPDATE translations SET text=? WHERE unit_id=?", (SAME, ids[s, k]))
    assert "宇宙服" not in {w["ja"] for w in cs.collect(conn, b.id)}
    conn.execute("UPDATE translations SET text=? WHERE unit_id=?", (OTHER, ids[0, 2]))
    conn.execute("INSERT INTO characters(id, book_id, canonical_name, aliases_json, known_from_ordinal, origin, "
                 "created_at, updated_at) VALUES ('cx', ?, '某人', ?, 1, 'llm', '', '')",
                 (b.id, json.dumps(["宇宙服"], ensure_ascii=False)))
    assert "宇宙服" not in {w["ja"] for w in cs.collect(conn, b.id)}


def test_words_that_contain_each_other_are_asked_together_with_the_terms_they_share_a_piece_with(conn, book):
    b, _ = book
    words = [{"ja": j} for j in ("高位", "学校", "高位悪魔", "剣", "悪魔")]
    assert [w["ja"] for w in cs._together(words)] == ["高位", "高位悪魔", "悪魔", "学校", "剣"]
    conn.execute("INSERT INTO glossary(book_id, source_term, target_term, category, verified, origin, updated_at) VALUES "
                 "(?, '消防服', '消防衣', 'term', 0, 'model', ''), (?, '宇宙服の人', '某人', 'character', 0, 'model', '')", (b.id, b.id))
    [(payload, _)] = cs.requests(conn, b.id, [{**_word(cs.collect(conn, b.id), "宇宙服"), "ja": "防服"}])
    assert payload["glossary"] == [{"ja": "消防服", "zh": "消防衣"}]


def test_the_step_sends_the_places_back_and_checks_them(conn, cfg, fixtures, book):
    from ..helpers import orchestrator_for, start_run

    b, ids = book
    sent: list = []

    def translate(payload, req):
        sent.extend(payload.get("review_feedback", []))
        out = default_translate(payload, req)
        for t in out["translations"]:
            t["translated_text"] = SAME
        return out

    def names(payload, req):
        w = next((w for w in payload["words"] if w["ja"] == "宇宙服"), None)
        return {"words": [{"ref": w["ref"], "variants": ["太空衣", "太空服"], "use": "太空衣", "reason": "同一件衣服",
                           "change": [p["ref"] for p in w["places"] if "太空服" in p["zh"]]}] if w else []}

    client = FakeLLM(responders={**RESPONDERS, "translate": translate, "consistency": names})
    _, rid, opts = start_run(conn, cfg, fixtures["basic"], client, mode="context")
    orch = orchestrator_for(conn, cfg, b, rid, opts, client)
    orch.prepare()
    stats = orch.consistency_pass(record_job=False)
    assert stats["words_named"] == 1 and stats["issues"] == 2 and stats["fixed"] == 2
    texts = [conn.execute("SELECT text FROM translations WHERE unit_id=? AND status='succeeded' ORDER BY id DESC",
                          (ids[s, 2],)).fetchone()[0].strip() for s in (0, 1)]
    assert texts == [SAME, SAME]
    issues = [i for x in sent for i in x["issues"]]
    assert issues and all(i["issue_type"] == cs.ISSUE and "太空服" in i["evidence"] and cs.FIX_NOTE in i["suggestion"]
                          for i in issues)
    checks = [i for c, p in zip(client.calls, client.payloads, strict=True) if c.stage == "fix_check" for i in p["items"]]
    assert checks and "太空衣" in str(checks) and cs.FIX_NOTE not in str(checks)


def test_it_comes_after_translating_and_before_proofreading_unless_switched_off(conn, cfg, fixtures):
    client = FakeLLM(responders=RESPONDERS)
    _, rid, s = run_book(conn, cfg, fixtures["basic"], client, mode="context")
    assert s.status == "completed"
    jobs = {r["stage"]: r["seq"] for r in conn.execute("SELECT stage, MIN(id) AS seq FROM jobs WHERE run_id=? GROUP BY "
                                                       "stage", (rid,))}
    assert jobs["false_friends"] < jobs["consistency"] < jobs["proofread"]
    cfg.context.consistency = False
    _, rid, _ = run_book(conn, cfg, fixtures["basic"], FakeLLM(responders=RESPONDERS), mode="context", force=True)
    assert not conn.execute("SELECT 1 FROM jobs WHERE run_id=? AND stage='consistency'", (rid,)).fetchone()
