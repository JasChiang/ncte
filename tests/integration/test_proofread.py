"""ADR-051: every paragraph checked against its source; a real error goes back to the translator."""

import json

from ncte.llm.fake import FakeLLM

from ..helpers import run_book
from ..scripted import RESPONDERS


def test_proofreading_sends_a_wrong_paragraph_back_to_the_translator(conn, cfg, fixtures):
    seen = []

    def proofread(payload, req):
        seen.append(payload)
        p = next(x for x in payload["paragraphs"] if x.get("speaker"))
        return {"issues": [{"unit_id": p["unit_id"], "kind": "meaning", "severity": "high", "quote": p["zh"][:4],
                            "problem": "原文是否定，譯文成了肯定", "fix": "改成否定"},
                           {"unit_id": p["unit_id"], "kind": "style", "severity": "low", "quote": "，",
                            "problem": "標點", "fix": "。"}]}  # a small slip: not worth a retranslation

    book, rid, _ = run_book(conn, cfg, fixtures["basic"], FakeLLM(responders={**RESPONDERS, "proofread": proofread}),
                            mode="context")
    assert seen and all("ja" in p and "zh" in p for p in seen[0]["paragraphs"])
    assert all(not k.startswith("_") for p in seen[0]["paragraphs"] for k in p)  # the program's own keys stay home
    assert "characters" in seen[0]
    found = conn.execute("SELECT type, severity FROM qa_findings WHERE run_id=? AND type LIKE 'review:proofread%'",
                         (rid,)).fetchall()
    # one stretch per chapter: one real error each, the low-severity slip dropped
    assert [tuple(f) for f in found] == [("review:proofread_meaning", "high")] * len(seen)
    job = conn.execute("SELECT status, checkpoint_json FROM jobs WHERE run_id=? AND stage='proofread'", (rid,)).fetchone()
    assert job["status"] == "succeeded" and f'"retranslated": {len(seen)}' in job["checkpoint_json"]


def test_proofread_command(tmp_path, fixtures):
    from typer.testing import CliRunner

    from ncte.cli import app

    ws, epub, r = tmp_path / "ws", str(fixtures["basic"]), CliRunner()
    assert r.invoke(app, ["-w", str(ws), "translate", epub, "--fake", "--mode", "context"]).exit_code == 0
    out = r.invoke(app, ["-w", str(ws), "proofread", epub, "--fake"])
    assert out.exit_code == 0 and "proofreading:" in out.output, out.output


def test_proofreading_reads_the_stretch_before_and_knows_who_lines_are_said_to(conn, cfg, fixtures):
    """Small stretches: each after the first gets the end of the one before (to read, not to check) when it is in the
    same chapter; a line's addressee, as read, comes with the paragraph."""
    seen = []

    def proofread(payload, req):
        seen.append(payload)
        return {"issues": []}

    cfg.context.proofread_chunk_units = 3
    run_book(conn, cfg, fixtures["basic"], FakeLLM(responders={**RESPONDERS, "proofread": proofread}), mode="context")
    assert len(seen) > 2
    at = {r[0]: r[1] for r in conn.execute("SELECT id, ordinal FROM units")}
    seen.sort(key=lambda p: at[p["paragraphs"][0]["unit_id"]])  # sent side by side: they arrive in any order
    assert "context_before" not in seen[0]
    later = [p for p in seen[1:] if "context_before" in p]
    assert later and all(1 <= len(p["context_before"]) <= 6 and set(p["context_before"][0]) == {"ja", "zh"}
                         for p in later)
    checked = {x["unit_id"] for p in seen for x in p["paragraphs"]}
    assert len(checked) == sum(len(p["paragraphs"]) for p in seen)  # every paragraph is checked once
    # a line said to someone (as read): the paragraph carries who, marked as a guess unless stated
    from ncte.analysis import proofread as pr

    u = conn.execute("SELECT * FROM utterances WHERE speaker_id_nullable IS NOT NULL LIMIT 1").fetchone()
    other = conn.execute("SELECT id FROM characters WHERE id!=? LIMIT 1", (u["speaker_id_nullable"],)).fetchone()[0]
    conn.execute("UPDATE utterances SET addressee_ids_json=?, addressee_status='inferred' WHERE id=?",
                 (f'["{other}"]', u["id"]))
    item = next(x for part in pr.chunks(conn, u["book_id"]) for x in part if x["unit_id"] == u["unit_id"])
    assert item["to"].endswith("（推測）") and other in item["_who"]


def test_with_verdicts_every_paragraph_is_answered_for(conn, cfg, fixtures):
    """Asked for a verdict on each paragraph, the request says so; paragraphs left without one are sent again alone
    (once), what still has none is counted and is not checked, and the pass is not complete (ADR-055)."""
    seen = []

    def proofread(payload, req):
        seen.append(payload)
        first = payload["paragraphs"][0]
        return {"checked": [{"unit_id": first["unit_id"], "gist": "打招呼", "ok": True}], "issues": []}

    cfg.context.proofread_verdicts = True
    book, rid, _ = run_book(conn, cfg, fixtures["basic"], FakeLLM(responders={**RESPONDERS, "proofread": proofread}),
                            mode="context")
    assert seen and all(p.get("verdicts") is True for p in seen)
    asked_first: list[str] = []
    agains = []
    for p in seen:
        ids = [x["unit_id"] for x in p["paragraphs"]]
        if set(ids) <= set(asked_first):
            agains.append(ids)
        else:
            asked_first += ids
    # each stretch is asked again once, with only what its first answer left without a verdict (not its first one)
    assert agains and len(agains) == len(seen) - len(agains)
    assert all(len(ids) == len(set(ids)) for ids in agains)
    job = conn.execute("SELECT status, checkpoint_json FROM jobs WHERE run_id=? AND stage='proofread'",
                       (rid,)).fetchone()
    cp = json.loads(job["checkpoint_json"])
    answered = len(seen)  # each request answered for its first paragraph
    assert cp["sent"] == len(asked_first) and cp["checked"] == answered
    assert cp["no_verdict"] == len(asked_first) - answered
    assert job["status"] == "partial"
    left = conn.execute("SELECT COUNT(*) FROM qa_findings WHERE run_id=? AND type='proofread_no_verdict'",
                        (rid,)).fetchone()[0]
    assert left == cp["no_verdict"]


def test_with_verdicts_answered_for_every_paragraph_the_pass_is_complete(conn, cfg, fixtures):
    seen = []

    def proofread(payload, req):
        seen.append(payload)
        return {"checked": [{"unit_id": x["unit_id"], "gist": "g", "ok": True} for x in payload["paragraphs"]],
                "issues": []}

    cfg.context.proofread_verdicts = True
    book, rid, _ = run_book(conn, cfg, fixtures["basic"], FakeLLM(responders={**RESPONDERS, "proofread": proofread}),
                            mode="context")
    job = conn.execute("SELECT status, checkpoint_json FROM jobs WHERE run_id=? AND stage='proofread'",
                       (rid,)).fetchone()
    cp = json.loads(job["checkpoint_json"])
    assert job["status"] == "succeeded" and cp["no_verdict"] == 0
    assert cp["checked"] == cp["sent"] == sum(len(p["paragraphs"]) for p in seen)


def test_the_commands_record_their_pass_so_a_whole_book_rerun_makes_it_complete(tmp_path, fixtures):
    """`ncte proofread` and `ncte reader-check` over the whole book record a job of their own, so a run that succeeds
    makes the pass complete again; run on chosen paragraphs only, they record none (the book was not checked whole,
    and a book already complete stays so)."""
    from typer.testing import CliRunner

    from ncte.cli import app
    from ncte.config import Config
    from ncte.reports.acceptance import acceptance
    from ncte.workspace import Workspace

    ws, epub, r = tmp_path / "ws", str(fixtures["basic"]), CliRunner()
    assert r.invoke(app, ["-w", str(ws), "translate", epub, "--fake", "--mode", "context"]).exit_code == 0
    cfg = Config()
    cfg.app.workspace = str(ws)

    def db(sql: str = "", stage: str = "proofread") -> tuple[str, bool, str]:
        w = Workspace(cfg)
        try:
            conn, book = w.open_book(epub)
            if sql:
                conn.execute(sql, (book.id, stage))
                conn.commit()
            last = conn.execute("SELECT status FROM jobs WHERE book_id=? AND stage=? ORDER BY id DESC LIMIT 1",
                                (book.id, stage)).fetchone()[0]
            ok = acceptance(conn, book.id)["checks"][f"{stage}_complete"]["ok"]
            uid = conn.execute("SELECT id FROM units WHERE book_id=? AND kind='text' AND translatable=1 "
                               "ORDER BY ordinal LIMIT 1", (book.id,)).fetchone()[0]
            return last, ok, uid
        finally:
            w.close()

    last, ok, uid = db()
    assert (last, ok) == ("succeeded", True)
    out = r.invoke(app, ["-w", str(ws), "proofread", epub, "--fake", "--unit-id", uid])
    assert out.exit_code == 0, out.output and "proofreading:" in out.output
    # chosen paragraphs only: not a pass over the book, so not recorded (a finished book stays complete)
    assert db()[:2] == ("succeeded", True)
    assert db("UPDATE jobs SET status='partial' WHERE book_id=? AND stage=?")[:2] == ("partial", False)
    out = r.invoke(app, ["-w", str(ws), "proofread", epub, "--fake"])
    assert out.exit_code == 0, out.output
    assert db()[:2] == ("succeeded", True)  # the whole book again: complete

    # an earlier reader's look left partial (a stretch refused): the command over the whole book completes it
    assert db("UPDATE jobs SET status='partial' WHERE book_id=? AND stage=?", "reader")[:2] == ("partial", False)
    out = r.invoke(app, ["-w", str(ws), "reader-check", epub, "--fake"])
    assert out.exit_code == 0, out.output
    assert db(stage="reader")[:2] == ("succeeded", True)


def test_a_second_reading_is_recorded_for_a_person_and_not_retranslated(conn, cfg, fixtures):
    """ADR-063: a passage the source lets be read two ways is not an error: it is kept as「兩種讀法」for a person to
    look at, never sent back to the translator."""
    from ncte.gui import data
    from ncte.llm.schemas import ProofreadIssue

    seen = []

    def proofread(payload, req):
        seen.append(payload)
        p = payload["paragraphs"][0]
        return {"issues": [{"unit_id": p["unit_id"], "kind": "ambiguity", "severity": "low", "quote": p["zh"][:4],
                            "problem": "原文也可以讀成在比年紀", "fix": "另一種讀法：比年紀"}]}

    assert "ambiguity" in ProofreadIssue.model_fields["kind"].annotation.__args__
    fake = FakeLLM(responders={**RESPONDERS, "proofread": proofread})
    book, rid, _ = run_book(conn, cfg, fixtures["basic"], fake, mode="context")
    found = conn.execute("SELECT unit_id, type, severity, evidence FROM qa_findings WHERE run_id=? AND "
                         "type LIKE 'review:proofread%'", (rid,)).fetchall()
    assert [(f["type"], f["severity"]) for f in found] == [("review:proofread_ambiguity", "low")] * len(seen)
    assert all("比年紀" in f["evidence"] for f in found)
    # no retranslation was asked for those paragraphs
    marks = ",".join("?" * len(found))
    assert not conn.execute(f"SELECT 1 FROM translations WHERE unit_id IN ({marks}) AND flags_json LIKE "
                            "'%review_retranslation%'", [f["unit_id"] for f in found]).fetchone()
    job = conn.execute("SELECT checkpoint_json FROM jobs WHERE run_id=? AND stage='proofread'", (rid,)).fetchone()
    assert f'"ambiguities": {len(seen)}' in job["checkpoint_json"] and '"retranslated": 0' in job["checkpoint_json"]
    # the review page shows it as a second reading
    shown = [u for u in data.units(conn, book)["units"] if u["readings"]]
    assert {u["id"] for u in shown} == {f["unit_id"] for f in found}
    assert "比年紀" in shown[0]["readings"][0]


def test_a_reading_chosen_where_chinese_can_keep_both_goes_back_to_the_translator(conn, cfg, fixtures):
    """ADR-084: when Chinese can keep both readings and the translation chose one, the finding (medium) goes back to
    the translator with its own note (write it so both hold, not the other reading), and the fix is checked."""
    from ncte.analysis.proofread import FIX_NOTE_AMBIGUITY
    from ncte.llm.fake import DEFAULTS

    asked: list = []

    def proofread(payload, req):
        p = payload["paragraphs"][0]
        if p["zh"].endswith("（改）"):
            return {"issues": []}
        return {"issues": [{"unit_id": p["unit_id"], "kind": "ambiguity", "severity": "medium", "quote": p["zh"][:4],
                            "problem": "對誰說原文沒交代", "fix": "不選邊的寫法"}]}

    def translate(payload, req):
        asked.extend(i for f in payload.get("review_feedback", []) for i in f["issues"])
        return (RESPONDERS.get("translate") or DEFAULTS["translate"])(payload, req)

    fake = FakeLLM(responders={**RESPONDERS, "proofread": proofread, "translate": translate})
    book, rid, _ = run_book(conn, cfg, fixtures["basic"], fake, mode="context")
    sent = [f for f in asked if f["issue_type"] == "proofread_ambiguity"]
    assert sent and all(FIX_NOTE_AMBIGUITY in f["suggestion"] for f in sent)
    assert any(c.stage == "fix_check" for c in fake.calls)
    rows = conn.execute("SELECT severity FROM qa_findings WHERE run_id=? AND type='review:proofread_ambiguity'",
                        (rid,)).fetchall()
    assert rows and all(r["severity"] == "medium" for r in rows)


def test_proofreading_and_the_readers_look_leave_book_matter_out(conn, cfg, fixtures, monkeypatch):
    """2.10: with ``skip_book_matter`` (the default), an afterword or colophon is translated but neither proofread
    nor read by the reader (as naming and the read pass leave it out); turned off, they look at it too."""
    import ncte.epub.matter as matter
    from ncte.library import import_book

    book, _ = import_book(conn, cfg, fixtures["basic"])
    hrefs = [r[0] for r in conn.execute("SELECT resource_href, MIN(ordinal) o FROM units WHERE book_id=? AND "
                                        "spine_index IS NOT NULL GROUP BY resource_href ORDER BY o", (book.id,))]
    monkeypatch.setattr(matter, "story_hrefs", lambda c, b: set(hrefs[:-1]))  # last file = afterword
    last = {r[0] for r in conn.execute("SELECT id FROM units WHERE book_id=? AND resource_href=? AND translatable=1 "
                                       "AND kind IN ('text','heading')", (book.id, hrefs[-1]))}
    assert last

    def looked(skip: bool) -> tuple[set[str], set[str]]:
        seen: dict[str, set[str]] = {"proofread": set(), "reader": set()}

        def note(task):
            def respond(payload, req):
                seen[task] |= {p["unit_id"] for p in payload["paragraphs"]}
                return {"issues": []}
            return respond

        cfg.context.skip_book_matter = skip
        fake = FakeLLM(responders={**RESPONDERS, "proofread": note("proofread"), "reader": note("reader")})
        run_book(conn, cfg, fixtures["basic"], fake, mode="context", force=True)
        return seen["proofread"], seen["reader"]

    proof, read = looked(True)
    assert proof and read and not (proof & last) and not (read & last)
    proof, read = looked(False)
    assert last <= proof and last <= read


def test_proofreading_and_the_fix_check_know_who_does_an_omitted_subject_s_action(conn, cfg, fixtures):
    """B1 (ADR-067): the read pass's sentences with a subject or object left out (who does it, to whom, how sure)
    come with their paragraph to proofreading and with the item to the fix check, named as known there."""
    from ..scripted import known, uid

    def analyze(payload, req):
        out = RESPONDERS["scene_analyze"](payload, req)
        if (u := uid(payload, "カイトは銀の鍵をミナに手渡した")):
            out["actions"] = [{"unit_id": u, "summary": "交出鑰匙", "subject_candidates": [known(payload, "カイト") or "new_2"],
                               "object_candidates": [known(payload, "ミナ") or "new_1"],
                               "resolution_status": "inferred"}]
        return out

    seen, checks = [], []

    def proofread(payload, req):
        seen.append(payload)
        hits = [p for p in payload["paragraphs"] if "銀の鍵をミナに" in p["ja"]]
        return {"issues": [{"unit_id": p["unit_id"], "kind": "meaning", "severity": "high", "quote": p["zh"][:4],
                            "problem": "交出鑰匙的人弄錯", "fix": "改"} for p in hits]}

    def fix_check(payload, req):
        checks.append(payload)
        return {"checks": []}

    run_book(conn, cfg, fixtures["basic"], FakeLLM(responders={**RESPONDERS, "scene_analyze": analyze,
                                                               "proofread": proofread, "fix_check": fix_check}),
             mode="context")
    paras = [p for s in seen for p in s["paragraphs"]]
    hit = next(p for p in paras if "銀の鍵をミナに" in p["ja"])
    assert hit["actions"] == [{"summary": "交出鑰匙", "subject_candidates": ["海斗"], "object_candidates": ["米娜"],
                               "resolution_status": "inferred"}]
    assert sum("actions" in p for p in paras) == 1  # only the paragraph that has one
    item = next(i for c in checks for i in c["items"] if "銀の鍵をミナに" in i["source"])
    assert item["actions"] == hit["actions"]


def test_the_fix_check_has_the_same_voice_and_habits_as_proofreading(conn, cfg, fixtures, monkeypatch):
    """B2 (ADR-067): the fix check's character cards carry the way of speaking and the house style's habits, as
    proofreading's do (for judging tone and voice fixes)."""
    from ncte.analysis import proofread as pr

    card = {"name": "海斗", "ja": "カイト", "gender": "male", "voice": "句子短、愛逞強", "habits": [{"ja": "俺様", "zh": "本大爺"}]}
    monkeypatch.setattr(pr, "cast", lambda conn, book_id, part: [dict(card)])
    checks = []

    def proofread(payload, req):
        p = payload["paragraphs"][0]
        return {"issues": [{"unit_id": p["unit_id"], "kind": "voice", "severity": "high", "quote": p["zh"][:4],
                            "problem": "口吻不像他", "fix": "改"}]}

    def fix_check(payload, req):
        checks.append(payload)
        return {"checks": []}

    run_book(conn, cfg, fixtures["basic"], FakeLLM(responders={**RESPONDERS, "proofread": proofread,
                                                               "fix_check": fix_check}), mode="context")
    assert checks and all(c["characters"] == [card] for c in checks)


def test_clumsy_chinese_is_polished_with_the_meaning_kept_and_the_check_reads_what_was_said(conn, cfg, fixtures):
    """Proofreading also polishes: a paragraph whose meaning is right but whose Chinese reads badly (``expression``)
    goes back with the note to keep the meaning; how the Chinese reads is not a claim about the source, so the fix
    check gets what the proofreader said and suggested, not the kind only."""
    from ncte.analysis import proofread as pr
    from ncte.llm.fake import default_translate
    from ncte.llm.schemas import ProofreadIssue

    assert "expression" in ProofreadIssue.model_fields["kind"].annotation.__args__
    asked, checks = [], []

    def proofread(payload, req):
        p = payload["paragraphs"][0]
        return {"issues": [{"unit_id": p["unit_id"], "kind": "expression", "severity": "medium", "quote": p["zh"][:4],
                            "problem": "語序照搬日文，讀者要回頭重看", "fix": "把修飾語拆成兩句"}]}

    def translate(payload, req):
        out = default_translate(payload, req)
        if "review_feedback" in payload:
            asked.append(payload["review_feedback"])
            for t in out["translations"]:
                t["translated_text"] += "（潤）"
        return out

    def fix_check(payload, req):
        checks.append(payload)
        return {"checks": [{"unit_id": i["unit_id"], "gist": "g", "verdict": "fixed", "new_error": "", "reason": "r"}
                           for i in payload["items"]]}

    book, rid, _ = run_book(conn, cfg, fixtures["basic"],
                            FakeLLM(responders={**RESPONDERS, "proofread": proofread, "translate": translate,
                                                "fix_check": fix_check}), mode="context")
    issues = [i for fb in asked for u in fb for i in u["issues"]]
    assert issues and all(i["issue_type"] == "proofread_expression" for i in issues)
    assert all(pr.FIX_NOTE_EXPRESSION in i["suggestion"] and pr.FIX_NOTE not in i["suggestion"] for i in issues)
    claims = [c for p in checks for i in p["items"] for c in i["issues"]]
    assert claims and all("讀者要回頭重看" in c and "把修飾語拆成兩句" in c and "只給類別" not in c and
                          pr.FIX_NOTE_EXPRESSION not in c for c in claims)
    assert not conn.execute("SELECT 1 FROM qa_findings WHERE run_id=? AND type='review:proofread_expression' AND "
                            "status='open'", (rid,)).fetchone()  # settled by the checked fix
