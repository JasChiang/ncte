"""ADR-124: before a translation is compared with its source, its Chinese is read by a request that sees nothing else."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from ncte.config import Config, proofread_chinese_first, reasoning_setting
from ncte.errors import ModelOutputError
from ncte.llm.fake import FakeLLM

from ..helpers import orchestrator_for, resume_run, run_book, start_run
from ..scripted import RESPONDERS

KANA = re.compile(r"[ぁ-んァ-ヶ]")


class Book:
    """Answers both steps and keeps what each was shown, in the order asked."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, dict[str, Any]]] = []
        self.flag: set[str] = set()
        self.unread: set[str] = set()  # the reading's answer leaves these out
        self.fail_reading = False
        self.no_verdict: set[str] = set()  # left out of the first answer about them

    def chinese_read(self, payload: dict[str, Any], req: Any) -> dict[str, Any]:
        self.asked.append(("read", payload))
        if self.fail_reading:
            raise ModelOutputError("no answer")
        return {"paragraphs": [{"unit_id": p["unit_id"], "clauses": [{"zh": "z", "who": "某人", "to": "", "says": "s"}],
                                "stuck": ""} for p in payload["paragraphs"] if p["unit_id"] not in self.unread]}

    def proofread(self, payload: dict[str, Any], req: Any) -> dict[str, Any]:
        self.asked.append(("compare", payload))
        ids = [p["unit_id"] for p in payload["paragraphs"]]
        issues = [{"unit_id": u, "kind": "meaning", "severity": "medium", "quote": "q", "problem": "讀者會接到別人身上",
                   "fix": "f"} for u in ids if u in self.flag]
        if not payload.get("chinese_read"):
            return {"issues": issues}
        given = [u for u in ids if u not in self.no_verdict]
        self.no_verdict -= set(ids)
        return {"checked": [{"unit_id": u, "differs": "人不對" if u in self.flag else ""} for u in given],
                "issues": issues}

    def client(self) -> FakeLLM:
        return FakeLLM(responders={**RESPONDERS, "chinese_read": self.chinese_read, "proofread": self.proofread})

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [p for k, p in self.asked if k == kind]


def _ids(payloads: list[dict[str, Any]]) -> list[str]:
    return [p["unit_id"] for pl in payloads for p in pl["paragraphs"]]


def _job(conn, rid) -> tuple[str, dict[str, Any]]:
    row = conn.execute("SELECT status, checkpoint_json FROM jobs WHERE run_id=? AND stage='proofread'", (rid,)).fetchone()
    return row["status"], json.loads(row["checkpoint_json"])


@pytest.fixture
def small(cfg):
    cfg.context.proofread_chinese_first = True
    cfg.context.proofread_compare_units = 3
    return cfg


def test_the_chinese_is_read_without_the_source_then_compared_with_it(conn, small, fixtures):
    b = Book()
    book, rid, s = run_book(conn, small, fixtures["basic"], b.client(), mode="context")
    assert s.status == "completed"
    read, compare = b.of("read"), b.of("compare")
    assert len(read) == len(compare) > 2 and sorted(_ids(read)) == sorted(_ids(compare))  # side by side: any order
    assert [k for k, _ in b.asked] == ["read"] * len(read) + ["compare"] * len(compare)  # all read before any compared
    # nothing of the source, nor of what was read from it, reaches the reader of the Chinese
    for p in read:
        assert set(p) <= {"task", "context_before", "paragraphs", "context_after", "people"}
        assert all(set(x) == {"unit_id", "zh"} for x in p["paragraphs"])
        assert all(set(x) == {"zh"} for x in [*p.get("context_before", []), *p.get("context_after", [])])
        assert all(set(x) <= {"name", "gender", "narrator", "relations"} for x in p["people"])
    sources = {r[0] for r in conn.execute("SELECT plain_text FROM units WHERE book_id=? AND translatable=1", (book.id,))
               if KANA.search(r[0])}
    shown = json.dumps(read, ensure_ascii=False)
    assert sources and not any(t.strip() in shown for t in sources)
    for p in compare:
        assert p["chinese_read"] is True and "verdicts" not in p
        assert all(x["zh_reading"]["clauses"][0]["who"] == "某人" and "ja" in x and "actions" not in x
                   for x in p["paragraphs"])
    assert any("context_after" in p for p in compare) and any("context_before" in p for p in compare)
    status, cp = _job(conn, rid)
    assert status == "succeeded" and cp["checked"] == len(_ids(compare)) and cp["no_verdict"] == 0


def test_what_the_comparison_finds_goes_back_to_the_translator(conn, small, fixtures):
    b = Book()
    real = b.proofread

    def proofread(payload, req):
        b.flag = b.flag or {payload["paragraphs"][0]["unit_id"]}
        return real(payload, req)

    b.proofread = proofread  # type: ignore[method-assign]
    _, rid, _ = run_book(conn, small, fixtures["basic"], b.client(), mode="context")
    found = conn.execute("SELECT unit_id, severity FROM qa_findings WHERE run_id=? AND type='review:proofread_meaning'",
                         (rid,)).fetchall()
    assert {r["unit_id"] for r in found} == b.flag and _job(conn, rid)[1]["retranslated"] == 1


@pytest.mark.parametrize(("chinese_first", "sent"), [(True, {"voice", "meaning", "expression", "style"}),
                                                       (False, set())])
def test_what_a_reader_takes_wrongly_is_sent_back_however_it_was_rated(conn, small, fixtures, chinese_first, sent):
    small.context.proofread_chinese_first = chinese_first
    small.context.proofread_chunk_units = 60
    b = Book()

    def proofread(payload, req):
        ids = [p["unit_id"] for p in payload["paragraphs"]]
        issues = [{"unit_id": ids[0], "kind": k, "severity": "low", "quote": "q", "problem": "p", "fix": "f"}
                  for k in ("meaning", "voice", "expression", "style")]
        return {**({"checked": [{"unit_id": u, "differs": ""} for u in ids]} if chinese_first else {}), "issues": issues}

    b.proofread = proofread  # type: ignore[method-assign]
    _, rid, _ = run_book(conn, small, fixtures["basic"], b.client(), mode="context")
    found = {r[0].removeprefix("review:proofread_") for r in conn.execute(
        "SELECT DISTINCT type FROM qa_findings WHERE run_id=? AND type LIKE 'review:proofread%'", (rid,))}
    assert found == sent


def test_a_stretch_whose_chinese_could_not_be_read_is_proofread_as_usual(conn, small, fixtures):
    b = Book()
    b.fail_reading = True
    _, rid, s = run_book(conn, small, fixtures["basic"], b.client(), mode="context")
    assert s.status == "completed"
    compare = b.of("compare")
    assert compare and not any("chinese_read" in p for p in compare)
    assert not any("zh_reading" in x for p in compare for x in p["paragraphs"])
    status, cp = _job(conn, rid)
    assert status == "succeeded" and cp["checked"] == len(_ids(compare))


def test_a_paragraph_left_without_a_verdict_is_asked_again_beside_its_reading(conn, small, fixtures):
    b = Book()
    real = b.chinese_read

    def chinese_read(payload, req):
        out = real(payload, req)
        b.no_verdict = b.no_verdict or {payload["paragraphs"][-1]["unit_id"]}
        return out

    b.chinese_read = chinese_read  # type: ignore[method-assign]
    _, rid, _ = run_book(conn, small, fixtures["basic"], b.client(), mode="context")
    compare = b.of("compare")
    again = [p for p in compare if len(p["paragraphs"]) == 1 and _ids(compare).count(p["paragraphs"][0]["unit_id"]) == 2]
    assert again and again[0]["chinese_read"] is True and "zh_reading" in again[0]["paragraphs"][0]
    assert _job(conn, rid)[0] == "succeeded"


@pytest.mark.parametrize("kind", ["read", "compare"])
def test_a_stopped_run_does_not_read_again_what_it_has(conn, small, fixtures, kind):
    small.openrouter.max_concurrency = 1
    b = Book()
    client = b.client()
    book, rid, opts = start_run(conn, small, fixtures["basic"], client, mode="context")
    orch = orchestrator_for(conn, small, book, rid, opts, client)
    real = client.complete

    def complete(req: Any) -> Any:
        out = real(req)
        if len(b.of(kind)) == 2:
            orch._stop_reason = "interrupted"
        return out

    client.complete = complete  # type: ignore[method-assign]
    assert orch.run().status == "interrupted"
    assert _job(conn, rid)[0] == "running"
    had = _ids(b.of("read"))
    compared = _ids(b.of("compare"))
    later = Book()
    assert resume_run(conn, small, rid, later.client()).status == "completed"
    assert not set(_ids(later.of("read"))) & set(had)
    assert sorted(_ids(later.of("compare")) + compared) == sorted(had + _ids(later.of("read")))
    assert all("zh_reading" in x for p in later.of("compare") for x in p["paragraphs"])
    assert _job(conn, rid)[0] == "succeeded"


@pytest.mark.parametrize(("cross", "compares"), [("claude/opus", True), ("codex/gpt-6.1-sol", False)])
def test_a_pass_on_another_companys_model_compares_only_where_measured(conn, small, fixtures, cross, compares):
    """ADR-126: the run's model reads the Chinese and mends, Claude compares; another source reads as before."""
    small.review.cross_proofread_model = cross
    b = Book()
    client = b.client()
    client.models = [*client.models, cross]
    asked: dict[str, set[tuple[str, str | None]]] = {}
    real = client.complete

    def complete(req: Any) -> Any:
        asked.setdefault(req.stage, set()).add((req.model, (req.extra.get("reasoning") or {}).get("effort")))
        return real(req)

    client.complete = complete  # type: ignore[method-assign]
    _, rid, _ = run_book(conn, small, fixtures["basic"], client, mode="context")
    assert _job(conn, rid)[0] == "succeeded" and "proofread" not in asked
    assert {m for m, _ in asked["proofread:cross"]} == {cross}
    assert bool(b.of("read")) is compares and all(("chinese_read" in p) is compares for p in b.of("compare"))
    if compares:
        assert cross not in {m for m, _ in asked["chinese_read"]}
        assert reasoning_setting(small, "proofread:cross") == "medium" != reasoning_setting(small, "proofread")


@pytest.mark.parametrize(("second", "error", "book_text", "finding"), [
    ("fixed", "", "after", "resolved"),  # the correction was right: it is the book's
    ("issue_invalid", "", "before", "dismissed_by_check"),  # the comparing model agrees with the check
    ("issue_invalid", "修正多了主詞", "before", "dismissed_by_check"),
    ("still_wrong", "", "before", "open"),  # the error stands and the correction is not right either: for a person
    ("undecided", "", "before", "dismissed_by_check"), ("fixed", "多了原文沒有的", "before", "open")])
def test_a_correction_the_fix_check_refused_is_read_once_more_by_the_comparing_model(
        conn, small, fixtures, second, error, book_text, finding):
    """ADR-130: two readings of the source disagree; the comparing model, told what the check objected, decides."""
    small.review.cross_proofread_model = "claude/opus"
    b, checks = Book(), []

    def proofread(payload, req):
        b.flag = b.flag or {payload["paragraphs"][0]["unit_id"]}
        return b.__class__.proofread(b, payload, req)

    def fix_check(payload, req):
        checks.append((req.stage, req.model, payload["items"]))
        cross = req.stage == "fix_check:cross"
        return {"checks": [{"unit_id": x["unit_id"], "gist": "g", "verdict": second if cross else "issue_invalid",
                            "new_error": error if cross else "", "reason": "原文沒有寫主詞"} for x in payload["items"]]}

    client = FakeLLM(responders={**RESPONDERS, "chinese_read": b.chinese_read, "proofread": proofread,
                                 "fix_check": fix_check})
    client.models = [*client.models, "claude/opus"]
    book, rid, opts = start_run(conn, small, fixtures["basic"], client, mode="context")
    orch = orchestrator_for(conn, small, book, rid, opts, client)
    orch.run()
    [uid] = b.flag
    [(_, own, _)] = [c for c in checks if c[0] == "fix_check" and any(x["unit_id"] == uid for x in c[2])]
    [(_, model, [item])] = [c for c in checks if c[0] == "fix_check:cross"]  # once, with the refused one only
    assert model == "claude/opus" != own and item["unit_id"] == uid
    assert item["first_check"] == {"verdict": "issue_invalid", "new_error": "", "reason": "原文沒有寫主詞"}
    assert "讀者會接到別人身上" in item["issues"][0]  # what the finder said, not only its kind
    from ncte.translation.cache import latest_texts

    assert latest_texts(conn, book.id)[uid]["text"] == item[book_text]
    assert {r[0] for r in conn.execute("SELECT status FROM qa_findings WHERE unit_id=? AND type='review:proofread_meaning'",
                                       (uid,))} == {finding}
    from ncte.translation.review import settle_disputes

    assert settle_disputes(orch)["disputed"] == 0  # asked once for each fix


def test_without_a_comparing_model_the_fix_check_has_the_last_word(conn, small, fixtures):
    b, stages = Book(), []

    def proofread(payload, req):
        b.flag = b.flag or {payload["paragraphs"][0]["unit_id"]}
        return b.__class__.proofread(b, payload, req)

    def fix_check(payload, req):
        stages.append(req.stage)
        return {"checks": [{"unit_id": x["unit_id"], "gist": "g", "verdict": "issue_invalid", "new_error": "",
                            "reason": "r"} for x in payload["items"]]}

    run_book(conn, small, fixtures["basic"], FakeLLM(responders={
        **RESPONDERS, "chinese_read": b.chinese_read, "proofread": proofread, "fix_check": fix_check}), mode="context")
    assert stages and set(stages) == {"fix_check"}


def test_it_is_on_only_for_agy_unless_chosen(tmp_path):
    from ncte.agent import runner

    cfg = Config()
    for provider, on in (("claude", False), ("openrouter", False), ("codex", False), ("agent", False), ("agy_agent", True)):
        cfg.openrouter.provider = provider  # type: ignore[assignment]
        assert proofread_chinese_first(cfg) is on, provider
    cfg.context.proofread_chinese_first = False
    assert not proofread_chinese_first(cfg)
    assert proofread_chinese_first(runner.engine_config(tmp_path, chinese_first=True))
    assert not proofread_chinese_first(runner.engine_config(tmp_path))  # an agent that answers everything in one talk


def test_agy_reads_the_chinese_in_sessions_of_its_own():
    """A session that has compared a stretch has seen the source of the paragraphs around the next one."""
    from ncte.agent.agy_driver import _PHASE_LABEL, _PHASE_OF, phase_of

    mine = phase_of("chinese_read")
    assert mine in _PHASE_LABEL and [s for s, p in _PHASE_OF.items() if p == mine] == ["chinese_read"]


def test_the_agent_is_asked_for_the_answer_the_engine_reads():
    from ncte.llm.schemas import ProofreadCompareOutput, ProofreadOutput, output_model

    assert output_model("proofread", {"chinese_read": True}) is ProofreadCompareOutput
    assert output_model("proofread", {"paragraphs": []}) is output_model("proofread:cross", {}) is ProofreadOutput


def test_a_session_that_looks_for_errors_gets_one_stretch(tmp_path):
    """One that went on from stretch to stretch reported half as much. The next stretch gets a new session at once,
    not after waiting for the one that is ending."""
    import threading
    import time

    from ncte.agent import agy_driver
    from ncte.agent.tasks import TaskQueue

    q = TaskQueue(tmp_path)
    done = threading.Event()
    talks: list[tuple[str, int]] = []

    def session(workspace, *, model, phase, max_tasks, worker=None, **_: Any) -> dict[str, Any]:
        n = 0
        while n < max_tasks and (t := q.claim_next(phase=phase, owner=worker)) is not None:
            time.sleep(0.5)  # long enough to be seen with it
            assert not q.submit(t.id, json.dumps({"paragraphs": []} if phase == "chinese" else {"issues": []}))
            n += 1
        talks.append((phase, n))
        time.sleep(0.5)  # a session takes a moment to end
        return {"status": "SUCCESS"}

    def engine() -> None:
        for stage in ("chinese_read", "proofread"):
            ids = [q.put(stage=stage, model="agent/model", schema=None, id_codes={},
                         messages=[{"role": "system", "content": "r"}, {"role": "user", "content": "{}"}])
                   for _ in range(3)]
            for t in ids:
                q.wait(t, poll=0.05, timeout=30)
        done.set()

    threading.Thread(target=engine, daemon=True).start()
    began = time.monotonic()
    agy_driver.drive_queue(tmp_path, model="m", engine_done=done, stop=threading.Event(), session_fn=session, workers=2)
    assert sorted(talks) == [("chinese", 1)] * 3 + [("proofread", 1)] * 3
    assert time.monotonic() - began < agy_driver.IDLE_SECONDS / 2
