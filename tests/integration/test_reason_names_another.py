"""ADR-127: a line whose reason names someone else than the person chosen is asked again, with that person among the
candidates."""

import json
import sqlite3
from typing import Any

from ncte.analysis import speaker_codes, verify
from ncte.analysis.scene import apply_scene_analysis, get_scene
from ncte.errors import EmptyAnswerError
from ncte.llm.fake import FakeLLM
from ncte.llm.schemas import SceneAnalysisOutput, VerifyOutput
from ncte.memory import repository as repo

from ..helpers import orchestrator_for, start_run

RUN: dict[str, Any] = {}  # book → what its run was started with


def _book(conn: sqlite3.Connection, cfg: Any, fixtures: Any) -> tuple[Any, dict[int, sqlite3.Row], sqlite3.Row]:
    book, _, _ = _run = start_run(conn, cfg, fixtures["basic"], FakeLLM(), mode="context")
    RUN[book.id] = _run
    u = {r["ordinal"]: r for r in conn.execute("SELECT * FROM units WHERE book_id=?", (book.id,))}
    return book, u, conn.execute("SELECT * FROM scenes WHERE book_id=? ORDER BY seq", (book.id,)).fetchone()


def _step(conn: sqlite3.Connection, cfg: Any, book: Any, client: FakeLLM) -> Any:
    """The run ready to do one step."""
    _, rid, opts = RUN[book.id]
    orch = orchestrator_for(conn, cfg, book, rid, opts, client)
    orch.prepare()
    return orch


def _in_scene(conn: sqlite3.Connection, scene: sqlite3.Row, texts: list[str]) -> list[str]:
    """The scene's first paragraphs rewritten; returns their unit ids."""
    ids = [r[0] for r in conn.execute("SELECT id FROM units WHERE scene_id=? AND kind='text' ORDER BY ordinal",
                                      (scene["id"],))]
    assert len(ids) >= len(texts)
    for i, uid in enumerate(ids):
        conn.execute("UPDATE units SET plain_text=? WHERE id=?", (texts[i] if i < len(texts) else "　静かだった。", uid))
    return ids[:len(texts)]


def _card(conn: sqlite3.Connection, book_id: str, unit: str, ja: str, zh: str, *aliases: str) -> str:
    return repo.upsert_character(conn, book_id, ja, name_zh=zh, aliases=list(aliases), unit_id=unit, ordinal=0,
                                 origin="test")[0]


def _line(unit: str, who: str, note: str, to: list[str]) -> dict[str, Any]:
    return {"unit_id": unit, "qi": 0, "status": "inferred", "speaker": who, "conflicts": [], "tag": "", "to": to,
            "candidates": [{"ref": who, "types": ["continuity"], "evidence": [unit], "note": note}]}


def _setup(conn: sqlite3.Connection, cfg: Any, fixtures: Any, first: str = "　マギーが飛びついてきた。") -> dict[str, Any]:
    """マギー's lines given to イザベ (the wrong code), the reasons naming 瑪格."""
    book, u, scene = _book(conn, cfg, fixtures)
    ids = _in_scene(conn, scene, [first, "「ロゼさまっ！」", "「マギー!?」", "「はい、わたくしです」"])
    shelly = _card(conn, book.id, u[0]["id"], "マルグリット", "瑪格麗特", "マギー")
    repo.ensure_glossary(conn, book.id, "マギー", "瑪格", category="character", origin="llm", first_unit_id=None)
    albe = _card(conn, book.id, u[0]["id"], "イザベラ", "伊莎貝拉")
    yuru = _card(conn, book.id, u[0]["id"], "ロザリンド", "羅莎琳", "ロゼ")
    answer = SceneAnalysisOutput.model_validate({
        "pov": None, "location": None, "time": None, "new_characters": [], "actions": [], "props": [],
        "uncertainties": [], "participants": [
            {"character_ref": albe, "presence": "explicit", "evidence_unit_ids": [ids[0]]},
            {"character_ref": yuru, "presence": "explicit", "evidence_unit_ids": [ids[2]]},
            {"character_ref": albe, "presence": "explicit", "evidence_unit_ids": [ids[3]]}],
        "utterances": [_line(ids[1], albe, "瑪格從旁飛撲過來", [yuru]), _line(ids[2], yuru, "羅莎琳驚訝叫出マギー", [albe]),
                       _line(ids[3], albe, "瑪格回應是自己", [yuru])]})
    apply_scene_analysis(conn, book.id, get_scene(conn, book.id, scene["id"]), answer)
    return {"book": book, "scene": scene["id"], "ids": ids, "shelly": shelly, "albe": albe, "yuru": yuru}


def _look(conn: sqlite3.Connection, s: dict[str, Any], who: list[str]) -> list[dict[str, Any]]:
    items = [i for i in verify.collect(conn, s["book"].id) if i["kind"] == "speaker"]
    parsed = VerifyOutput.model_validate({"items": [{"ref": i["ref"], "answer": w, "reason": "原文"}
                                                    for i, w in zip(items, who, strict=True)]})
    verify.apply(conn, s["book"].id, items, parsed, lambda *a: None)
    return items


def _state(conn: sqlite3.Connection, s: dict[str, Any]) -> tuple[list[str | None], list[list[str]], list[str]]:
    rows = conn.execute("SELECT ut.* FROM utterances ut JOIN units u ON u.id=ut.unit_id WHERE ut.scene_id=? ORDER BY "
                        "u.ordinal", (s["scene"],)).fetchall()
    state = json.loads(conn.execute("SELECT state_json FROM scenes WHERE id=? AND book_id=?",
                                    (s["scene"], s["book"].id)).fetchone()[0])
    return ([r["speaker_id_nullable"] for r in rows], [json.loads(r["addressee_ids_json"]) for r in rows],
            [p["character_id"] for p in state["participants"]])


def _listeners(conn: sqlite3.Connection, s: dict[str, Any], answer: str) -> list[dict[str, Any]]:
    items = verify.listener_items(conn, s["book"].id)
    parsed = VerifyOutput.model_validate({"items": [{"ref": i["ref"], "answer": answer, "reason": "原文"} for i in items]})
    verify.apply(conn, s["book"].id, items, parsed, lambda *a: None)
    return items


def test_a_reason_naming_someone_else_sends_the_line_to_the_second_look_with_them_as_a_candidate(conn, cfg, fixtures):
    s = _setup(conn, cfg, fixtures)
    assert verify.listener_items(conn, s["book"].id) == []  # nothing found wrong yet
    items = _look(conn, s, [s["shelly"], s["shelly"]])
    assert [i["quote"] for i in items] == ["「ロゼさまっ！」", "「はい、わたくしです」"]  # not the line whose reason fits
    assert all(s["shelly"] in i["candidates"] for i in items)  # nobody in the scene's record was her
    [item] = _listeners(conn, s, s["shelly"])  # the line said to the wrong code is asked too
    assert item["quote"] == "「マギー!?」" and {s["shelly"], s["albe"]} <= set(item["candidates"])
    assert s["yuru"] not in item["candidates"]  # who says it
    assert speaker_codes.follow(conn, s["book"].id) == 1
    speakers, to, present = _state(conn, s)
    assert speakers == [s["shelly"], s["yuru"], s["shelly"]]
    assert to == [[s["yuru"]], [s["shelly"]], [s["yuru"]]]
    assert present == [s["shelly"], s["yuru"]]  # once each
    assert speaker_codes.follow(conn, s["book"].id) == 0 and verify.listener_items(conn, s["book"].id) == []


def test_a_listener_answered_as_first_read_stays_and_is_not_asked_again(conn, cfg, fixtures):
    s = _setup(conn, cfg, fixtures)
    _look(conn, s, [s["shelly"], s["shelly"]])
    assert len(_listeners(conn, s, s["albe"])) == 1 and verify.listener_items(conn, s["book"].id) == []
    assert speaker_codes.follow(conn, s["book"].id) == 0
    assert _state(conn, s)[1][1] == [s["albe"]] and s["albe"] in _state(conn, s)[2]


def test_the_second_look_leaves_the_scene_when_a_line_stays_theirs(conn, cfg, fixtures):
    s = _setup(conn, cfg, fixtures)
    _look(conn, s, [s["shelly"], s["albe"]])
    assert speaker_codes.follow(conn, s["book"].id) == 0
    assert _state(conn, s)[0] == [s["shelly"], s["yuru"], s["albe"]]


def test_the_step_asks_who_the_lines_are_said_to_once_the_speakers_are_known(conn, cfg, fixtures):
    s = _setup(conn, cfg, fixtures)
    asked = []

    def look(payload: dict[str, Any], req: Any) -> dict[str, Any]:
        kinds = [i["kind"] for i in payload["items"]]
        asked.append(kinds)
        return {"items": [{"ref": i["ref"], "answer": next(c for c, n in i["candidates"].items() if "マルグリット" in n),
                           "reason": "原文"} for i in payload["items"] if i["kind"] in ("speaker", "listener")]}
    _step(conn, cfg, s["book"], FakeLLM(responders={"verify": look})).verify_pass(record_job=False)
    assert [set(k) & {"speaker", "listener"} for k in asked] == [{"speaker"}, {"listener"}]
    assert _state(conn, s)[1][1] == [s["shelly"]] and s["albe"] not in _state(conn, s)[2]


def test_a_resumed_look_asks_only_who_the_lines_are_said_to_and_counts_it(conn, cfg, fixtures):
    s, asked, ended = _setup(conn, cfg, fixtures), [], []

    def look(kinds: tuple[str, ...]) -> Any:
        def answer(payload: dict[str, Any], req: Any) -> dict[str, Any]:
            asked.extend(i["kind"] for i in payload["items"])
            if not {i["kind"] for i in payload["items"]} & set(kinds):
                raise EmptyAnswerError("empty answer")
            return {"items": [{"ref": i["ref"], "answer": next((c for c, n in i["candidates"].items() if "マルグリット" in n),
                                                               "unknown"), "reason": "原文"}
                              for i in payload["items"] if i["kind"] in kinds]}
        return answer

    def job() -> tuple[str, dict[str, Any]]:
        r = conn.execute("SELECT status, checkpoint_json FROM jobs WHERE run_id=? AND stage='verify'",
                         (RUN[s["book"].id][1],)).fetchone()
        return r[0], json.loads(r[1] or "{}")

    conn.execute("INSERT INTO jobs(book_id, run_id, stage, target_id, seq, status, updated_at) VALUES "
                 "(?, ?, 'verify', ?, 0, 'pending', 't')", (s["book"].id, RUN[s["book"].id][1], s["book"].id))
    _step(conn, cfg, s["book"], FakeLLM(responders={"verify": look(("speaker",))})).verify_pass()
    status, left = job()
    assert status == "partial" and any(r.startswith("l:") for r in left["unasked_ids"])
    assert _state(conn, s)[1][1] == [s["albe"]]
    asked.clear()
    orch = _step(conn, cfg, s["book"], FakeLLM(responders={"verify": look(("speaker", "listener"))}))
    end = orch._end_step
    orch._end_step = lambda *a, **k: (ended.append(k["answered"]), end(*a, **k))[1]
    orch.verify_pass()
    assert "listener" in asked and "speaker" not in asked
    assert _state(conn, s)[1][1] == [s["shelly"]]
    assert ended[0] >= 1  # the answers that came late are counted, so a translation made before them is said to lack them


def test_what_a_reason_may_name_without_contradicting_the_choice():
    names = {"a": {"莉亞"}, "b": {"羅莎琳", "ロゼ"}, "c": {"水精靈"}, "d": {"嬌小水精靈"}}
    assert speaker_codes.named_instead("稱呼ロゼ並託付", "a", {"b"}, names) == set()  # the person spoken to
    assert speaker_codes.named_instead("莉亞回應羅莎琳", "a", set(), names) == set()
    assert speaker_codes.named_instead("羅莎琳回應", "a", set(), names) == {"b"}
    assert speaker_codes.named_instead("嬌小水精靈在哭", "d", set(), names) == set()  # part of the chosen one's name
    assert speaker_codes.named_instead("接續上一句", "a", set(), names) == set()
