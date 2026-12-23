"""An agent as the model (`ncte agent`, the MCP server): the engine runs a whole book while a stand-in agent takes
each task, answers it with the offline fake model and submits it."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from ncte.agent import runner
from ncte.agent.tasks import TaskQueue
from ncte.llm.base import LLMRequest
from ncte.llm.fake import FakeLLM
from ncte.translation.translator import COMPACT_JSON


def answer_with_fake(queue: TaskQueue, done: threading.Event, seen: list[tuple[str, str | None]]) -> None:
    fake = FakeLLM(models=["agent/model"])
    spoiled = False
    while not done.is_set():
        t = queue.claim_next()
        if t is None:
            time.sleep(0.02)
            continue
        seen.append((t.stage.split(":")[0], t.effort))
        assert COMPACT_JSON.strip() in t.instructions, t.stage  # how to answer comes with every task's instructions
        req = LLMRequest(stage=t.stage, model=t.model, schema_name="x", json_schema=t.schema, id_codes=t.id_codes,
                         messages=[{"role": "system", "content": t.instructions}, {"role": "user", "content": t.input}])
        text = fake.complete(req).content
        if not spoiled:  # an answer that does not fit the schema is refused and can be corrected
            spoiled = True
            assert queue.submit(t.id, '{"nothing": 1}')
        assert queue.submit(t.id, text) == [], t.stage


def test_a_book_is_translated_with_an_agent_as_the_model(tmp_path: Path, fixtures):
    ws = tmp_path / "ws"
    queue = TaskQueue(ws)
    done = threading.Event()
    seen: list[tuple[str, str | None]] = []
    agent = threading.Thread(target=answer_with_fake, args=(queue, done, seen), daemon=True)
    agent.start()
    try:
        summary = runner.serve(ws, fixtures["basic"])
    finally:
        done.set()
    assert summary["status"] == "completed", summary
    efforts = dict(seen)
    assert {"scene_analyze", "memory_update", "translate", "proofread"} <= set(efforts)
    assert efforts["translate"] == "medium" and efforts["proofread"] == "high"  # each task at its step's level
    st = runner.status(ws)
    assert st["open"] == 0 and st["run_status"] == "completed" and st["translated"] > 0
    out = runner.export(ws, tmp_path / "out.epub")
    assert Path(out["output"]).exists() and out["ok"]
    from ncte.workspace import Workspace

    w = Workspace(runner.engine_config(ws))
    conn = w.find_run(st["run_id"])
    rows = conn.execute("SELECT model, cost_usd FROM llm_requests WHERE run_id=?", (st["run_id"],)).fetchall()
    w.close()
    assert rows and all(r[0] == "agent/model" and r[1] == 0 for r in rows)  # nothing went to an API


def test_requests_sent_at_once_get_their_own_tasks(tmp_path):
    q = TaskQueue(tmp_path)

    def put(i: int) -> str:
        return q.put(stage="translate", model="m", messages=[{"role": "user", "content": f"req {i}"}],
                     schema=None, id_codes={})

    with ThreadPoolExecutor(16) as pool:
        ids = list(pool.map(put, range(200)))
    assert len(set(ids)) == 200
    assert sorted(q.load(t).input for t in ids) == sorted(f"req {i}" for i in range(200))


def test_an_abandoned_claim_is_taken_again_and_an_answer_is_not_overwritten(tmp_path):
    q = TaskQueue(tmp_path)
    tid = q.put(stage="translate", model="agent/model", messages=[{"role": "user", "content": "{}"}], schema=None,
                id_codes={})
    assert q.claim_next(now=1000.0).id == tid
    assert q.claim_next(now=1001.0) is None  # taken
    assert q.claim_next(now=1000.0 + 3600).id == tid  # given up on: free again
    ok = json.dumps({"translations": [{"unit_id": "P1", "translated_text": "好"}]})
    assert q.submit(tid, f"```json\n{ok}\n```") == []
    assert q.submit(tid, ok) == [f"{tid} is already answered"]
    assert q.wait(tid) == ok


def test_an_agent_run_is_not_continued_through_an_api(tmp_path):
    from ncte.cli import make_client
    from ncte.errors import NCTEError

    with pytest.raises(NCTEError, match="ncte agent resume"):
        make_client(runner.engine_config(tmp_path))


def test_the_mcp_tools_drive_the_same_queue(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    from ncte.agent import mcp_server

    q = TaskQueue(tmp_path)
    tid = q.put(stage="naming", model="m", messages=[{"role": "user", "content": "{}"}], schema=None, id_codes={},
                effort="high")
    monkeypatch.setattr(runner, "status", lambda ws: {"status": "running", "engine_alive": True})
    task = mcp_server.ncte_next_task(str(tmp_path))
    assert task["task_id"] == tid and task["effort"] == "high"
    assert mcp_server.ncte_submit(str(tmp_path), tid, "not json")["accepted"] is False
    assert mcp_server.ncte_next_task(str(tmp_path), wait_seconds=0)["task_id"] is None


def test_agent_read_only_stops_before_translating(tmp_path: Path, fixtures):
    ws = tmp_path / "ws"
    queue = TaskQueue(ws)
    done = threading.Event()
    seen: list[tuple[str, str | None]] = []
    agent = threading.Thread(target=answer_with_fake, args=(queue, done, seen), daemon=True)
    agent.start()
    try:
        summary = runner.serve(ws, fixtures["basic"], read_only=True)
    finally:
        done.set()
    assert summary["status"] == "completed", summary
    stages = {s for s, _ in seen}
    assert "scene_analyze" in stages and "translate" not in stages
    st = runner.status(ws)
    assert st["run_status"] == "completed" and st.get("translated", 0) == 0


def test_the_engine_runs_in_its_own_process_between_the_agents_calls(tmp_path, fixtures):
    ws = tmp_path / "ws"
    with pytest.raises(FileNotFoundError):
        runner.start_detached(ws, tmp_path / "missing.epub")
    runner.start_detached(ws, fixtures["basic"], limit=6)
    done = threading.Event()
    seen: list[tuple[str, str | None]] = []
    agent = threading.Thread(target=answer_with_fake, args=(TaskQueue(ws), done, seen), daemon=True)
    agent.start()
    try:
        for _ in range(600):
            st = runner.status(ws)
            if st.get("status") not in ("starting", "running"):
                break
            time.sleep(0.1)
    finally:
        done.set()
    assert st["status"] == "completed" and st["run_status"] == "completed", st.get("log_tail")


def test_the_task_file_says_how_to_answer_once(tmp_path: Path):
    """The task file carries the step's instructions (which say how to answer, ``COMPACT_JSON``) and adds no second,
    different wording of the same rule."""
    from typer.testing import CliRunner

    from ncte.cli import app

    ws = tmp_path / "ws"
    TaskQueue(ws).put(stage="translate", model="agent/model", schema={"type": "object"}, id_codes={},
                      messages=[{"role": "system", "content": "規則" + COMPACT_JSON}, {"role": "user", "content": "{}"}])
    out = CliRunner().invoke(app, ["agent", "next", "-w", str(ws)])
    assert out.exit_code == 0, out.output
    text = Path(json.loads(out.output)["file"]).read_text(encoding="utf-8")
    assert text.count(COMPACT_JSON.strip()) == 1
    assert text.count("code fence") == 1 and "no prose" not in text  # only COMPACT_JSON says it


def test_file_backed_tasks_phase_boundary_and_check_draft(tmp_path: Path, monkeypatch):
    pytest.importorskip("mcp")
    from ncte.agent import mcp_server

    q = TaskQueue(tmp_path)
    src = "⟦1⟧ミナ⟦/1⟧は笑った。"
    inp1 = json.dumps({"scene_id": "s_000_01", "units": [{"unit_id": "u1", "source": src}],
                       "glossary": [{"source_term": "ミナ", "target_term": "米娜", "verified": True}]},
                      ensure_ascii=False)
    inp2 = json.dumps({"scene_id": "s_000_02", "units": [{"unit_id": "u2", "source": "「行くぞ」"}]},
                      ensure_ascii=False)
    t1 = q.put(stage="translate", model="agent/model",
               messages=[{"role": "system", "content": "翻譯規則A"}, {"role": "user", "content": inp1}],
               schema={"type": "object"}, id_codes={})
    t2 = q.put(stage="translate", model="agent/model",
               messages=[{"role": "system", "content": "翻譯規則A"}, {"role": "user", "content": inp2}],
               schema={"type": "object"}, id_codes={})

    # Same system prompt is deduplicated into one rules file
    a, b = q.load(t1), q.load(t2)
    assert a.rules_file == b.rules_file and Path(a.rules_file).is_file()
    assert a.scene_id == "s_000_01" and b.scene_id == "s_000_02"
    assert Path(a.input_file).is_file() and Path(a.schema_file).is_file()

    # Phase/scene filter returns phase_done without claiming the wrong task
    monkeypatch.setattr(runner, "status", lambda ws: {"status": "running", "engine_alive": True})
    miss = mcp_server.ncte_next_task(str(tmp_path), wait_seconds=0, compact=True, phase="translate", scene_id="s_000_02")
    assert miss["task_id"] is None and miss["phase_done"] is True
    assert miss["next_phase"] == "translate" and miss["next_scene_id"] == "s_000_01"
    assert not (q.root / "claims" / t1).exists()

    got = mcp_server.ncte_next_task(str(tmp_path), wait_seconds=0, compact=True, phase="translate", scene_id="s_000_01")
    assert got["task_id"] == t1 and got["unit_count"] == 1 and "instructions" not in got
    assert got["rules_file"] == a.rules_file

    # ncte_check_draft catches bad JSON, missing unit_id, placeholder error, simplified glyph & glossary mismatch
    assert not mcp_server.ncte_check_draft(str(tmp_path), t1, "oops")["ok"]
    miss_u = mcp_server.ncte_check_draft(str(tmp_path), t1, json.dumps({"translations": []}))
    assert not miss_u["ok"] and miss_u["alignment_errors"]
    bad_qa = mcp_server.ncte_check_draft(str(tmp_path), t1, json.dumps(
        {"translations": [{"unit_id": "u1", "translated_text": "米奈笑了。"}]}))
    assert not bad_qa["ok"]
    types = {f["type"] for f in bad_qa["qa_findings"]}
    assert "placeholder_error" in types and "glossary_mismatch" in types
    simp = mcp_server.ncte_check_draft(str(tmp_path), t1, json.dumps(
        {"translations": [{"unit_id": "u1", "translated_text": "⟦1⟧米娜⟦/1⟧们笑了。"}]}))
    assert not simp["ok"] and any(f["type"] == "non_taiwan_glyph" for f in simp["qa_findings"])

    # Valid draft passes and does NOT record an answer
    ok = mcp_server.ncte_check_draft(str(tmp_path), t1, json.dumps(
        {"translations": [{"unit_id": "u1", "translated_text": "⟦1⟧米娜⟦/1⟧笑了。"}]}))
    assert ok["ok"] is True and ok["schema_errors"] == [] and ok["alignment_errors"] == []
    assert not (q.root / "answers" / f"{t1}.json").exists()


def test_submit_check_qa_owner_claims_and_parallel_workers(tmp_path: Path, monkeypatch):
    pytest.importorskip("mcp")
    from ncte.agent import agy_driver, mcp_server

    # 1. ncte_submit(..., check_qa=True) rejects blocking QA / alignment errors in one step and accepts when clean
    q = TaskQueue(tmp_path / "qa")
    src = "⟦1⟧ミナ⟦/1⟧は笑った。"
    inp = json.dumps({"scene_id": "s_000_01", "units": [{"unit_id": "u1", "source": src}],
                      "glossary": [{"source_term": "ミナ", "target_term": "米娜", "verified": True}]},
                     ensure_ascii=False)
    tid = q.put(stage="translate", model="agent/model",
                messages=[{"role": "system", "content": "規則"}, {"role": "user", "content": inp}],
                schema={"type": "object"}, id_codes={})
    bad_miss = mcp_server.ncte_submit(str(q.root.parent), tid, json.dumps({"translations": []}))
    assert bad_miss["accepted"] is False and bad_miss["problems"]
    assert not (q.root / "answers" / f"{tid}.json").exists()

    bad_ph = mcp_server.ncte_submit(str(q.root.parent), tid, json.dumps(
        {"translations": [{"unit_id": "u1", "translated_text": "米奈们笑了。"}]}))
    assert bad_ph["accepted"] is False
    joined = " ".join(bad_ph["problems"])
    assert "placeholder_error" in joined and "glossary_mismatch" in joined and "non_taiwan_glyph" in joined
    assert not (q.root / "answers" / f"{tid}.json").exists()

    good = mcp_server.ncte_submit(str(q.root.parent), tid, json.dumps(
        {"translations": [{"unit_id": "u1", "translated_text": "⟦1⟧米娜⟦/1⟧笑了。"}]}))
    assert good["accepted"] is True and good["problems"] == []
    assert (q.root / "answers" / f"{tid}.json").exists()

    # 2. Worker-owned claims isolate release_claims(owner=...)
    q2 = TaskQueue(tmp_path / "own")
    a = q2.put(stage="translate", model="agent/model",
               messages=[{"role": "system", "content": "r"}, {"role": "user", "content": json.dumps({"scene_id": "s1"})}],
               schema=None, id_codes={})
    b = q2.put(stage="translate", model="agent/model",
               messages=[{"role": "system", "content": "r"}, {"role": "user", "content": json.dumps({"scene_id": "s2"})}],
               schema=None, id_codes={})
    assert q2.claim_next(owner="w1").id == a
    assert q2.claim_next(owner="w2").id == b
    assert q2.open_unclaimed() == []
    assert q2.release_claims(owner="w1") == 1
    assert q2.open_unclaimed() == [a]  # w2's claim is untouched
    assert q2.release_claims() == 1
    assert q2.open_unclaimed() == [a, b]

    # 3. Multi-worker drive_queue overlaps 2 parallel sessions and does not pin scene_id
    q3 = TaskQueue(tmp_path / "par")
    for idx in (1, 2):
        q3.put(stage="translate", model="agent/model",
               messages=[{"role": "system", "content": "r"},
                         {"role": "user", "content": json.dumps(
                             {"scene_id": f"s_000_0{idx}", "units": [{"unit_id": f"u{idx}", "source": "a"}]})}],
               schema=None, id_codes={})
    engine_done = threading.Event()
    stop = threading.Event()
    both_entered = threading.Barrier(2, timeout=5.0)
    seen_scenes: list[str | None] = []
    seen_workers: set[str] = set()
    lock = threading.Lock()

    def parallel_session(workspace: Path, *, model: str, phase: str, scene_id: str | None,
                         max_tasks: int, stop: threading.Event, cwd=None, worker: str = "") -> dict:
        with lock:
            seen_scenes.append(scene_id)
            seen_workers.add(worker)
        t = TaskQueue(workspace).claim_next(phase=phase, owner=worker)
        assert t is not None
        both_entered.wait()  # proves both workers run concurrently
        assert TaskQueue(workspace).submit(t.id, json.dumps({"translations": [{"unit_id": "u", "translated_text": "好"}]})) == []
        if not TaskQueue(workspace).open_tasks():
            engine_done.set()
        return {"status": "SUCCESS", "done": 1}

    sessions = agy_driver.drive_queue(
        tmp_path / "par", model="m", engine_done=engine_done, stop=stop,
        max_tasks_per_session=6, session_fn=parallel_session, workers=2,
    )
    assert len(sessions) == 2
    assert seen_scenes == [None, None]  # no per-scene pinning churn
    assert seen_workers == {"w1", "w2"}
    assert not TaskQueue(tmp_path / "par").open_tasks()

    # 4. session_prompt drops mandatory ncte_check_draft double-JSON call
    prompt = agy_driver.session_prompt(tmp_path / "par", "translate", max_tasks=6, worker="w1")
    assert "ncte_check_draft" not in prompt
    assert 'worker="w1"' in prompt

