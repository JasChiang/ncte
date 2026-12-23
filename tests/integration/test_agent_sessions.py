"""What an agent's session is told and what becomes of its answers (ADR-122): offline, with stand-in sessions."""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from ncte.agent import agy_driver, runner
from ncte.agent.tasks import TaskQueue
from ncte.errors import NCTEError


def _ask(q: TaskQueue, source: str = "a", **extra: object) -> str:
    asked = {"scene_id": "s_000_01", "units": [{"unit_id": "u1", "source": source}], **extra}
    return q.put(stage="translate", model="agent/model", schema=None, id_codes={},
                 messages=[{"role": "system", "content": "r"},
                           {"role": "user", "content": json.dumps(asked, ensure_ascii=False)}])


def _submit(q: TaskQueue, tid: str, text: str) -> list[str]:
    return q.submit(tid, json.dumps({"translations": [{"unit_id": "u1", "translated_text": text}]}, ensure_ascii=False),
                    check_qa=True)


@pytest.mark.parametrize(("text", "right"), [
    ("⟦1⟧⟦2⟧重要⟦/2⟧的話，現在就說吧。⟦/1⟧", True),
    ("⟦2⟧重要⟦/2⟧⟦1⟧的話，現在就說吧。⟦/1⟧", False),
])
def test_markup_inside_markup_is_checked_as_the_engine_does(tmp_path: Path, text: str, right: bool):
    """The right answer was refused and the flattened one taken, which the engine then refused: the paragraph stayed
    Japanese."""
    q = TaskQueue(tmp_path)
    assert (_submit(q, _ask(q, "⟦1⟧⟦2⟧重要⟦/2⟧な話を、今しよう。⟦/1⟧"), text) == []) is right


def test_markup_next_to_markup_and_single_marks(tmp_path: Path):
    q = TaskQueue(tmp_path)
    assert _submit(q, _ask(q, "⟦1⟧朝⟦/1⟧の⟦2/⟧市場を⟦3⟧歩く⟦/3⟧。"), "在⟦1⟧早晨⟦/1⟧的⟦2/⟧市場裡⟦3⟧走著⟦/3⟧。") == []


@pytest.mark.parametrize(("source", "text", "extra"), [
    ("カラオケに行こう、と彼は言った。", "他說：去唱KTV吧。", {}),
    ("それを取って、と彼は言った。", "他說：把那個拿過來。", {"glossary": [
        {"source_term": "それ", "target_term": "聖杯", "verified": True}]}),
])
def test_only_what_the_engine_refuses_is_refused(tmp_path: Path, source: str, text: str, extra: dict):
    """A string's look (a Latin word, a term said with a pronoun) is judged later, with context."""
    q = TaskQueue(tmp_path)
    tid = _ask(q, source, **extra)
    draft = q.check_draft(tid, json.dumps({"translations": [{"unit_id": "u1", "translated_text": text}]}))
    assert any(f["severity"] == "high" for f in draft["qa_findings"])  # still said
    assert draft["ok"] is True and _submit(q, tid, text) == []


@pytest.mark.parametrize(("error", "kind"), [
    ("An internal error occurred. Please try again.", "transient"),
    ("You have reached your quota. Sign in with another account or wait 3h", "quota"),
    ("RESOURCE_EXHAUSTED: quota resets in 1401s", "quota"),
    ("HTTP 429", "quota"),
    ("HTTP 401: please sign in", "fatal"),
    ("unknown flag: --settings", "fatal"),
    ("request took 14290 ms", "transient"),
])
def test_what_a_failed_session_means(error: str, kind: str):
    assert agy_driver._classify_error({"error": error}) == kind


def test_only_a_used_up_window_is_waited_for(monkeypatch):
    now = time.time()
    plan: dict[str, dict] = {"5h": {"used": 0.08, "resets_at": now + 4 * 3600}, "weekly": {"used": 0.3, "resets_at": now + 9e5}}
    monkeypatch.setattr(agy_driver, "_read_quota", lambda *_a: {"windows": plan})
    assert agy_driver._quota_wait_seconds(None, "m") == agy_driver.QUOTA_FALLBACK_WAIT
    plan["5h"]["used"] = 0.97
    assert agy_driver._quota_wait_seconds(None, "m") > 3 * 3600


def test_the_plans_usage_is_read_from_what_agy_answers(tmp_path: Path):
    """The shape of agy 1.6.2: the numbers are under ``command.data``; read from the top, there never were any."""
    answer = {"status": "SUCCESS", "response": "…", "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"window": "weekly", "remaining_fraction": 0.47, "reset_time": "2026-12-24T14:52:14Z"},
            {"window": "5h", "remaining_fraction": 0.02, "reset_time": "2026-12-23T07:17:45Z"}]}]}}}
    exe = tmp_path / "agy"
    exe.write_text(f"#!/bin/sh\ncat <<'EOF'\n{json.dumps(answer)}\nEOF\n")
    exe.chmod(0o755)
    usage = agy_driver._read_quota(str(exe), "gemini-4-hydrogen-medium")
    assert usage is not None and usage["windows"]["5h"]["used"] == 0.98


@pytest.mark.parametrize(("workers", "takes"), [(2, False), (5, False), (3, True)])
def test_sessions_that_never_answer_end_the_run(tmp_path: Path, workers: int, takes: bool):
    """They end at different times, so one was always running: the run never stopped, and each was the plan's quota."""
    q = TaskQueue(tmp_path)
    for i in range(8):
        _ask(q, f"a{i}")
    n, rnd = [0], random.Random(1)
    done, stop = threading.Event(), threading.Event()

    def idle(workspace: Path, *, model: str, phase: str, max_tasks: int, stop: threading.Event, scene_id=None, cwd=None,
             worker: str = "") -> dict:
        n[0] += 1
        if takes:
            q.claim_next(phase=phase, owner=worker)
        stop.wait(rnd.uniform(0.5, 1.5))
        return {"status": "SUCCESS"}

    timer = threading.Timer(30, lambda: (done.set(), stop.set()))
    timer.start()
    try:
        with pytest.raises(NCTEError):
            agy_driver.drive_queue(tmp_path, model="m", engine_done=done, stop=stop, session_fn=idle, workers=workers)
    finally:
        timer.cancel()
    assert not done.is_set() and n[0] <= agy_driver.MAX_EMPTY_SESSIONS * workers * 2 + workers


def test_a_session_that_says_a_lot_ends(tmp_path: Path, monkeypatch):
    """What it wrote stayed in a pipe of some 64 KB until its end, which then never came."""
    code = "import json,sys; sys.stderr.write('x'*300000); print(json.dumps({'status':'SUCCESS','response':'y'*300000}))"
    monkeypatch.setattr(agy_driver, "session_args", lambda *a, **k: [sys.executable, "-c", code])
    monkeypatch.setattr(agy_driver.shutil, "which", lambda *_a, **_k: sys.executable)
    TaskQueue(tmp_path)
    started = time.monotonic()
    stop = threading.Event()
    timer = threading.Timer(20, stop.set)
    timer.start()
    try:
        res = agy_driver.run_agy_session(tmp_path, model="m", phase="translate", stop=stop, cwd=tmp_path)
    finally:
        timer.cancel()
    assert res["status"] == "SUCCESS" and time.monotonic() - started < 15


def test_a_task_goes_to_one_session(tmp_path: Path):
    q = TaskQueue(tmp_path)
    ids = [_ask(q, f"a{i}") for i in range(150)]

    def session(k: int) -> list[str]:
        own, got = TaskQueue(tmp_path), []
        while (t := own.claim_next(owner=f"w{k}")) is not None:
            got.append(t.id)
        return got

    with ThreadPoolExecutor(8) as pool:
        got = [tid for ids_ in pool.map(session, range(8)) for tid in ids_]
    assert sorted(got) == sorted(ids)


def test_a_second_start_leaves_the_first_ones_state(tmp_path: Path, fixtures, monkeypatch):
    """It said "error, nobody at work" of a run that was at work: that one could no longer be stopped."""
    from ncte.translation.context_pipeline import ContextOrchestrator
    from ncte.translation.run_lock import RunLocked

    first = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        q = TaskQueue(tmp_path)
        q.set_state(run_id="r_first", book_id="b_first", status="running", pid=first.pid, error=None)

        def locked(self) -> None:
            raise RunLocked({"pid": first.pid, "source": "cli"})

        monkeypatch.setattr(ContextOrchestrator, "run", locked)
        with pytest.raises(RunLocked):
            runner.serve(tmp_path, fixtures["basic"])
        st = q.state()
        assert (st["run_id"], st["status"], st["pid"], st["error"]) == ("r_first", "running", first.pid, None)
    finally:
        first.kill()
        first.wait()
    with pytest.raises(RunLocked):  # nobody of this folder is at work: then the reason is said
        runner.serve(tmp_path, fixtures["basic"])
    assert q.state()["status"] == "error" and q.state()["pid"] is None


def test_the_pages_own_process_is_not_interrupted_from_outside(tmp_path: Path):
    TaskQueue(tmp_path).set_state(status="running", pid=os.getpid(), source="gui")
    assert runner.stop(tmp_path) is False  # a signal would end the page's server
