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
    assert "placeholder_error" in joined and "non_taiwan_glyph" in joined
    assert "glossary_mismatch" not in joined  # the engine keeps those and has them judged with context (ADR-122)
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



def _put(q: TaskQueue, stage: str, scene: str = "s1") -> str:
    return q.put(stage=stage, model="agent/model",
                 messages=[{"role": "system", "content": "r"},
                           {"role": "user", "content": json.dumps({"scene_id": scene})}], schema=None, id_codes={})


def test_serial_steps_keep_one_session_with_two_workers(tmp_path: Path):
    """Reading asks one question at a time: the session already working takes the next one; a second session is not
    started for it (27 tasks once took 24 sessions, ADR-120)."""
    from ncte.agent import agy_driver

    q = TaskQueue(tmp_path)
    engine_done, stop = threading.Event(), threading.Event()
    total = 5

    def engine() -> None:  # the next question only after the answer to the one before
        for _ in range(total):
            tid = _put(q, "scene_analyze")
            q.wait(tid, poll=0.05)
        engine_done.set()

    def session(workspace: Path, *, model: str, phase: str, scene_id, max_tasks: int, stop, cwd=None,
                worker: str = "") -> dict:
        mine = TaskQueue(workspace)
        end = time.monotonic() + 20.0
        while time.monotonic() < end and not engine_done.is_set():
            t = mine.claim_next(phase=phase, owner=worker)
            if t is None:
                time.sleep(0.05)
                continue
            time.sleep(0.1)
            (mine.root / "answers" / f"{t.id}.json").write_text(json.dumps({"text": "{}"}), encoding="utf-8")
            time.sleep(0.4)  # the agent's own turn between an answer and the next claim
        return {"status": "SUCCESS"}

    threading.Thread(target=engine, daemon=True).start()
    sessions = agy_driver.drive_queue(tmp_path, model="m", engine_done=engine_done, stop=stop, session_fn=session,
                                      workers=2)
    assert len(sessions) == 1


def test_tasks_nobody_waits_for_are_dropped_when_a_run_starts(tmp_path: Path):
    """A stopped engine leaves its question open: the next run (maybe another book's) never answers it."""
    q = TaskQueue(tmp_path)
    old, answered = _put(q, "translate"), _put(q, "translate")
    (q.root / "answers" / f"{answered}.json").write_text(json.dumps({"text": "{}"}), encoding="utf-8")
    assert q.claim_next(owner="w1").id == old
    assert q.drop_open() == 1
    assert q.open_tasks() == []
    assert _put(q, "translate") not in (old, answered)  # an id is never used twice


def test_a_task_another_running_process_waits_for_is_kept(tmp_path: Path):
    """The page and a command may share a workspace: one's start does not take the other's open question."""
    import subprocess
    import sys

    q = TaskQueue(tmp_path)
    kept, dead = _put(q, "translate"), _put(q, "translate")
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    try:
        for tid, pid in ((kept, other.pid), (dead, gone.pid)):
            path = q.root / "tasks" / f"{tid}.json"
            path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "pid": pid}), encoding="utf-8")
        assert q.drop_open() == 1
        assert q.open_tasks() == [kept]
    finally:
        other.kill()
        other.wait()


def test_agy_session_runs_apart_with_only_its_own_tools(tmp_path: Path, monkeypatch):
    """The book's text is in front of the agent: it runs in an empty folder, not in NCTE's (which holds ``.env``), and
    may only take and answer tasks and read the two folders they are in (ADR-120)."""
    from ncte.agent import agy_driver

    project = tmp_path / "project"
    project.mkdir()
    (project / ".env").write_text("OPENROUTER_API_KEY=x", encoding="utf-8")
    monkeypatch.chdir(project)
    seen = tmp_path / "seen.json"
    exe = tmp_path / "agy"
    exe.write_text("#!/usr/bin/env python3\nimport json, os, pathlib, sys\n"
                   f"pathlib.Path({str(seen)!r}).write_text(json.dumps({{'argv': sys.argv[1:], 'cwd': os.getcwd(), "
                   "'files': [str(p) for p in pathlib.Path('.').rglob('*') if p.is_file()]}))\n"
                   "print('refused: read_file(/x)', file=sys.stderr)\nprint(json.dumps({'status': 'SUCCESS'}))\n",
                   encoding="utf-8")
    exe.chmod(0o755)
    ws = tmp_path / "ws"
    res = agy_driver.run_agy_session(ws, model="m", phase="translate", binary=str(exe))
    assert res["status"] == "SUCCESS"
    assert "refused: read_file(/x)" in agy_driver._no_answer(res)  # a refusal is not lost when the session "succeeds"
    got = json.loads(seen.read_text(encoding="utf-8"))
    argv = got["argv"]
    assert "--dangerously-skip-permissions" not in argv
    assert not Path(got["cwd"]).is_relative_to(project.resolve()) and not Path(got["cwd"]).exists()
    assert [Path(f).name for f in got["files"]] == ["SKILL.md"]
    root = (ws / "agent").resolve()
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--add-dir"] == [str(root / "rules"), str(root / "work")]
    st = json.loads(argv[argv.index("--settings") + 1])
    allow, deny = st["permissions"]["allow"], st["permissions"]["deny"]
    assert st["allowNonWorkspaceAccess"] is False
    assert set(allow) == {"mcp(ncte/ncte_next_task)", "mcp(ncte/ncte_submit)", "mcp(ncte/ncte_check_draft)",
                          "mcp(ncte/ncte_status)", f"read_file({root / 'rules'})", f"read_file({root / 'work'})"}
    assert {"command(*)", "write_file(*)", "read_url(*)", "mcp(ncte/ncte_export)",
            f"read_file({project.resolve() / '.env'})"} <= set(deny)


def test_every_tool_of_the_mcp_server_is_decided_for_a_session():
    """A tool added to the server later is either allowed or closed to a session, on purpose."""
    pytest.importorskip("mcp")
    import re

    from ncte.agent import agy_driver, mcp_server

    tools = set(re.findall(r"@server\.tool\(\)\ndef (\w+)", Path(mcp_server.__file__).read_text(encoding="utf-8")))
    assert tools - {"ncte_official_status"} == set(agy_driver.SESSION_TOOLS) | set(agy_driver.CLOSED_TOOLS)


def test_agent_run_sends_a_step_of_another_source_there(tmp_path: Path, fixtures, monkeypatch):
    """agy (or any agent) does the bulk; the proofreading pass set to Codex goes to Codex, not into the agent's queue
    (ADR-120)."""
    from ncte import cli

    codex = FakeLLM(models=["codex/gpt-6.1-sol"])
    codex.name = "codex"
    asked: list[str] = []
    plain = codex.complete

    def complete(req: LLMRequest):
        asked.append(req.stage)
        return plain(req)

    codex.complete = complete  # type: ignore[method-assign]
    monkeypatch.setattr(cli, "_codex_client", lambda cfg, log=None: codex)
    q, done, seen = TaskQueue(tmp_path), threading.Event(), []
    t = threading.Thread(target=answer_with_fake, args=(q, done, seen), daemon=True)
    t.start()
    try:
        out = runner.serve(tmp_path, fixtures["basic"], cross_proofread="codex/gpt-6.1-sol")
    finally:
        done.set()
        t.join(timeout=5)
    assert out["status"] == "completed"
    assert "proofread" in {a.split(":")[0] for a in asked}
    assert {a.split(":")[0] for a in asked} <= {"proofread"}
    assert "translate" in {s for s, _ in seen}
