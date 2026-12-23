"""ADR-118: GUI & CLI support for Antigravity Translation Agent (`agy_agent`), read-only mode, and official edition."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
import zipfile
from http.server import HTTPServer
from pathlib import Path
from urllib.parse import quote

import pytest

from ncte.agent import agy_driver, runner
from ncte.agent.tasks import TaskQueue
from ncte.config import AGY_AGENT_MODEL, load_config
from ncte.gui.runner import Runner
from ncte.gui.server import App, make_handler
from ncte.llm.base import LLMRequest
from ncte.llm.fake import FakeLLM
from ncte.workspace import Workspace

from ..scripted import RESPONDERS


def _make_site(tmp_path: Path, *, client: str = "fake", agy_session_fn=None, fake_llm=None):
    cfg = load_config(workspace=str(tmp_path / "ws"))
    cfg.openrouter.provider = "openrouter"
    llm = fake_llm or FakeLLM(models=[cfg.openrouter.model], responders=RESPONDERS)
    ws = Workspace(cfg)
    runner = Runner(cfg, lambda _c: llm, client=client, agy_session_fn=agy_session_fn)
    app = App(ws, token="t0k", runner=runner, env_path=tmp_path / ".env")
    httpd = HTTPServer(("127.0.0.1", 0), make_handler(app, 0))
    port = httpd.server_address[1]
    httpd.RequestHandlerClass = make_handler(app, port)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def call(path, body=None, raw=None, headers=None):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data,
                                     method="GET" if data is None else "POST")
        req.add_header("X-NCTE-Token", "t0k")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req) as r:
                out = r.read()
                return r.status, (json.loads(out) if r.headers.get_content_type() == "application/json" else out)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    return call, app, runner, httpd


def _wait_done(call, bid: str, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    last = {}
    while time.monotonic() < deadline:
        _, last = call(f"/api/book/{bid}/run")
        if not last.get("busy") and (last.get("run") or {}).get("status") not in (None, "running", "created"):
            return last
        time.sleep(0.05)
    raise AssertionError(f"run did not finish in time: {last}")


def _make_zh_epub(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" '
                    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
                    '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
                    '</rootfiles></container>')
        zf.writestr("OEBPS/ch1.xhtml", '<?xml version="1.0" encoding="utf-8"?>'
                    '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh-TW"><head><title>第一章</title></head>'
                    '<body><h1>第一章　銀鑰匙</h1>'
                    '<p>早晨的市場已經擠滿了人。</p>'
                    '<p>「凱特，你遲到了喔。」</p>'
                    '<p>米娜雙手抱胸說道。</p></body></html>')
        zf.writestr("OEBPS/nav.xhtml", '<?xml version="1.0" encoding="utf-8"?>'
                    '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
                    '<head><title>目次</title></head><body><nav epub:type="toc"><ol>'
                    '<li><a href="ch1.xhtml">第一章　銀鑰匙</a></li></ol></nav></body></html>')
        zf.writestr("OEBPS/content.opf", '<?xml version="1.0" encoding="utf-8"?>'
                    '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
                    '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                    '<dc:identifier id="id">zh-test</dc:identifier><dc:title>銀鑰匙與公主</dc:title>'
                    '<dc:language>zh-TW</dc:language></metadata><manifest>'
                    '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
                    '<item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
                    '</manifest><spine><itemref idref="ch1"/></spine></package>')
    return path


def test_gui_agy_agent_settings_and_raw_agy_still_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("NCTE_LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("NCTE_AGY_AGENT_MODEL", AGY_AGENT_MODEL)
    monkeypatch.setattr(agy_driver, "agy_agent_status",
                        lambda: {"agy": "/usr/local/bin/agy", "mcp": True, "ready": True})
    call, app, _, httpd = _make_site(tmp_path)
    try:
        # Legacy raw proxy `agy` stays strictly disabled (ADR-105)
        st, _ = call("/api/settings/provider", {"provider": "agy"})
        assert st == 400

        # New Translation Agent provider `agy_agent` works and exposes model options
        st, out = call("/api/settings/provider", {"provider": "agy_agent"})
        assert st == 200 and out["provider"] == "agy_agent" and out["set"] is True and out["mcp"] is True
        st, s = call("/api/settings")
        assert st == 200 and s["provider"] == "agy_agent" and s["agy_model"] == AGY_AGENT_MODEL
        assert any(m["id"] == "gemini-4-hydrogen-medium" for m in s["agy_models"])

        # Reject invalid slug, persist valid slug
        assert call("/api/settings/agy-model", {"model": "bad model!"})[0] == 400
        st, m = call("/api/settings/agy-model", {"model": "gemini-helium-medium"})
        assert st == 200 and m["agy_model"] == "gemini-helium-medium"
        assert app.ws.cfg.openrouter.model == "agent/gemini-helium-medium"
        env_text = (tmp_path / ".env").read_text(encoding="utf-8")
        assert "NCTE_LLM_PROVIDER=agy_agent" in env_text
        assert "NCTE_AGY_AGENT_MODEL=gemini-helium-medium" in env_text
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_gui_agy_agent_runs_phase_sessions_and_pauses_cleanly(tmp_path, monkeypatch, fixtures):
    monkeypatch.setenv("NCTE_LLM_PROVIDER", "openrouter")
    monkeypatch.setattr(agy_driver, "agy_agent_status",
                        lambda: {"agy": "/usr/local/bin/agy", "mcp": True, "ready": True})
    phases_seen: list[str] = []
    alive: list[bool | None] = []
    fake_model = FakeLLM(models=["agent/gemini-4-hydrogen-medium"], responders=RESPONDERS)

    def fake_session(workspace: Path, *, model: str, phase: str, max_tasks: int, stop: threading.Event,
                     scene_id=None, cwd=None):
        phases_seen.append(phase)
        alive.append(runner.status(workspace).get("engine_alive"))  # what a session is told: false ends it at a gap
        q = TaskQueue(workspace)
        done = 0
        while done < max_tasks and not stop.is_set():
            t = q.claim_next()
            if t is None:
                break
            req = LLMRequest(stage=t.stage, model=t.model, schema_name="x", json_schema=t.schema,
                             id_codes=t.id_codes,
                             messages=[{"role": "system", "content": t.instructions},
                                       {"role": "user", "content": t.input}])
            ans = fake_model.complete(req).content
            assert q.submit(t.id, ans) == []
            done += 1
        return {"status": "SUCCESS", "done": done}

    # Test real agy_agent client path (client="agy_agent", NOT "fake")
    call, app, _, httpd = _make_site(tmp_path, client="agy_agent", agy_session_fn=fake_session)
    try:
        call("/api/settings/provider", {"provider": "agy_agent"})
        _, up = call("/api/upload", raw=fixtures["basic"].read_bytes(),
                     headers={"X-Filename": quote(fixtures["basic"].name)})
        _, imp = call("/api/import", {"upload": up["upload"]})
        bid = imp["book_id"]

        # Estimate works offline for agy_agent
        st, est = call(f"/api/book/{bid}/estimate", {})
        assert st == 200 and est["provider"] == "agy_agent" and est["units"] > 0

        # Read-only run completes with 0 translations
        st, _ = call(f"/api/book/{bid}/start", {"read_only": True})
        assert st == 200
        prog = _wait_done(call, bid)
        assert prog["run"]["status"] == "completed" and prog["run"]["read_only"] is True
        assert "read" in phases_seen and "translate" not in phases_seen
        _, ov = call(f"/api/book/{bid}/overview")
        assert ov["translated"] == 0

        # Full translation run completes via phase-scoped sessions
        phases_seen.clear()
        st, _ = call(f"/api/book/{bid}/start", {"read_only": False})
        assert st == 200
        prog2 = _wait_done(call, bid)
        assert prog2["run"]["status"] == "completed" and prog2["run"]["read_only"] is False
        assert "translate" in phases_seen
        _, ov2 = call(f"/api/book/{bid}/overview")
        assert ov2["translated"] > 0
        assert alive and all(alive)
        after = runner.status(tmp_path / "ws")
        assert after["status"] == "stopped" and not after.get("engine_alive")
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_gui_agy_agent_pause_interrupts_cleanly(tmp_path, monkeypatch, fixtures):
    monkeypatch.setenv("NCTE_LLM_PROVIDER", "openrouter")
    monkeypatch.setattr(agy_driver, "agy_agent_status",
                        lambda: {"agy": "/usr/local/bin/agy", "mcp": True, "ready": True})
    entered = threading.Event()

    def blocking_session(workspace: Path, *, model: str, phase: str, max_tasks: int, stop: threading.Event,
                         scene_id=None, cwd=None):
        entered.set()
        stop.wait(10)
        return {"status": "INTERRUPTED"}

    call, _, _, httpd = _make_site(tmp_path, client="agy_agent", agy_session_fn=blocking_session)
    try:
        call("/api/settings/provider", {"provider": "agy_agent"})
        _, up = call("/api/upload", raw=fixtures["basic"].read_bytes(),
                     headers={"X-Filename": quote(fixtures["basic"].name)})
        bid = call("/api/import", {"upload": up["upload"]})[1]["book_id"]
        assert call(f"/api/book/{bid}/start", {})[0] == 200
        assert entered.wait(10)
        assert call("/api/run/pause", {})[1]["pausing"] is True
        prog = _wait_done(call, bid)
        assert prog["run"]["status"] == "interrupted"
        assert prog["error"] is None
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_gui_extraction_in_the_background_can_be_stopped(tmp_path, monkeypatch, fixtures):
    """The page answers while the names are taken, no other work starts meanwhile, and taking them is never shown as
    the book's own run (it was: "read only, finished", for a book nobody had read)."""
    monkeypatch.setenv("NCTE_LLM_PROVIDER", "openrouter")
    entered, go_on = threading.Event(), threading.Event()

    def slow(payload, _req):
        entered.set()
        assert go_on.wait(20)
        return {"names": [], "address": []}

    fake = FakeLLM(models=["google/gemini-3.8-flash"], responders={**RESPONDERS, "official_extract": slow})
    call, _, _, httpd = _make_site(tmp_path, fake_llm=fake)
    try:
        _, up = call("/api/upload", raw=fixtures["basic"].read_bytes(),
                     headers={"X-Filename": quote(fixtures["basic"].name)})
        bid = call("/api/import", {"upload": up["upload"]})[1]["book_id"]
        zh = _make_zh_epub(tmp_path / "zh.epub")
        assert call(f"/api/book/{bid}/official/import", raw=zh.read_bytes(), headers={"X-Filename": "zh.epub"})[0] == 200
        assert call(f"/api/book/{bid}/official/extract", {})[0] == 200
        assert entered.wait(10)
        assert call(f"/api/book/{bid}/official")[1]["extract"]["running"] is True
        run = call(f"/api/book/{bid}/run")[1]
        assert run["run"] is None and run["busy"] is False and run["extracting"] is True
        assert call(f"/api/book/{bid}/start", {})[0] != 200  # one thing at a time
        assert call("/api/run/pause", {})[1]["pausing"] is True
        go_on.set()
        deadline = time.monotonic() + 20
        while (x := call(f"/api/book/{bid}/official")[1]["extract"])["running"]:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert x["stopped"] is True and x["error"] is None
        run = call(f"/api/book/{bid}/run")[1]
        assert run["run"] is None and run["extracting"] is False
    finally:
        go_on.set()
        httpd.shutdown()
        httpd.server_close()


def test_gui_read_only_and_official_import_extract(tmp_path, monkeypatch, fixtures):
    monkeypatch.setenv("NCTE_LLM_PROVIDER", "openrouter")
    zh_path = _make_zh_epub(tmp_path / "銀鑰匙_官方版.epub")

    go = threading.Event()

    def fake_extract(payload, _req):
        go.wait(30)  # still running when the page is told so
        pairs = payload["pairs"]
        hit = next((p for p in pairs if "銀の鍵" in p["ja"] and "銀鑰匙" in p["zh"]), None)
        if not hit:
            return {"names": [], "address": []}
        return {"names": [{"ja": "銀の鍵", "zh": "銀鑰匙", "category": "item", "unit_id": hit["unit_id"]}],
                "address": []}

    fake = FakeLLM(models=["google/gemini-3.8-flash"], responders={**RESPONDERS, "official_extract": fake_extract})
    call, _, _, httpd = _make_site(tmp_path, fake_llm=fake)
    try:
        _, up = call("/api/upload", raw=fixtures["basic"].read_bytes(),
                     headers={"X-Filename": quote(fixtures["basic"].name)})
        bid = call("/api/import", {"upload": up["upload"]})[1]["book_id"]

        # Start read-only via GUI endpoint
        assert call(f"/api/book/{bid}/start", {"read_only": True})[0] == 200
        prog = _wait_done(call, bid)
        assert prog["run"]["status"] == "completed" and prog["run"]["read_only"] is True
        assert call(f"/api/book/{bid}/overview")[1]["translated"] == 0

        # Official status initially unaligned
        assert call(f"/api/book/{bid}/official")[1]["aligned"] is False

        # Upload & align official Chinese EPUB (URL-encoded CJK filename in X-Filename header)
        st, imp_off = call(f"/api/book/{bid}/official/import", raw=zh_path.read_bytes(),
                           headers={"X-Filename": quote(zh_path.name)})
        assert st == 200 and imp_off["aligned"] >= 2 and imp_off["status"]["aligned"] is True

        # Extract official names & verify status count updated
        st, ex = call(f"/api/book/{bid}/official/extract", {})
        assert st == 200 and ex["running"] is True  # in the background: the page keeps answering meanwhile
        go.set()
        deadline = time.monotonic() + 30
        while (now := call(f"/api/book/{bid}/official")[1])["extract"]["running"]:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert now["extract"]["error"] is None and now["extract"]["done"] == now["extract"]["total"] >= 1
        assert now["extract"]["result"]["names_applied"] >= 1 and now["official_glossary"] >= 1
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize("stage,phase", [
    ("scene_analyze", "read"),
    ("memory_update", "read"),
    ("verify", "post_read"),
    ("naming", "post_read"),
    ("translate", "translate"),
    ("review", "check"),
    ("chinese_read", "chinese"),  # never in a session that has seen the source (ADR-124)
    ("proofread", "proofread"),
    ("reader", "check"),
    ("fix_check:proofread", "check"),
])
def test_agy_driver_phase_mapping(stage, phase):
    assert agy_driver.phase_of(stage) == phase


def test_task_queue_release_claims(tmp_path: Path):
    q = TaskQueue(tmp_path)
    tid = q.put(stage="translate", model="agent/model",
                messages=[{"role": "system", "content": "r"}, {"role": "user", "content": "{}"}],
                schema=None, id_codes={})
    claimed = q.claim_next()
    assert claimed is not None and claimed.id == tid
    assert q.claim_next() is None
    assert q.release_claims() == 1
    assert q.release_claims() == 0
    reclaimed = q.claim_next()
    assert reclaimed is not None and reclaimed.id == tid


def test_agy_driver_quota_wait_and_continue(tmp_path: Path):
    q = TaskQueue(tmp_path)
    tid = q.put(stage="translate", model="agent/model",
                messages=[{"role": "system", "content": "r"}, {"role": "user", "content": "{}"}],
                schema=None, id_codes={})
    done = threading.Event()
    stop = threading.Event()
    slept: list[float] = []
    calls = {"n": 0}

    def fake_session(workspace: Path, *, model: str, phase: str, max_tasks: int, stop: threading.Event,
                     scene_id=None, cwd=None):
        calls["n"] += 1
        t = q.claim_next()
        if calls["n"] <= 2:
            # Leave claim stranded on purpose to verify release_claims() clears it after error
            assert t is not None and t.id == tid
            return {"status": "ERROR", "error": "RESOURCE_EXHAUSTED: 5h quota limit reached"}
        assert t is not None and t.id == tid
        assert q.submit(t.id, json.dumps({"translations": [{"unit_id": "P1", "translated_text": "好"}]})) == []
        done.set()
        return {"status": "SUCCESS"}

    sessions = agy_driver.drive_queue(
        tmp_path, model="gemini-4-hydrogen-medium", engine_done=done, stop=stop,
        session_fn=fake_session, sleep_fn=slept.append, quota_wait_fn=lambda _m: 45.0,
    )
    assert len(sessions) == 3
    assert slept == [45.0, 45.0]


def test_agy_driver_transient_retry_and_exhaustion(tmp_path: Path):
    from ncte.errors import NCTEError

    q = TaskQueue(tmp_path)
    q.put(stage="translate", model="agent/model",
          messages=[{"role": "system", "content": "r"}, {"role": "user", "content": "{}"}],
          schema=None, id_codes={})
    done = threading.Event()
    stop = threading.Event()
    slept: list[float] = []
    calls = {"n": 0}

    def failing_session(workspace: Path, *, model: str, phase: str, max_tasks: int, stop: threading.Event,
                        scene_id=None, cwd=None):
        calls["n"] += 1
        return {"status": "ERROR", "error": "network connection reset"}

    with pytest.raises(NCTEError, match="network connection reset"):
        agy_driver.drive_queue(
            tmp_path, model="gemini-4-hydrogen-medium", engine_done=done, stop=stop,
            session_fn=failing_session, sleep_fn=slept.append, retry_waits=(1.0, 2.0),
        )
    assert calls["n"] == 3
    assert slept == [1.0, 2.0]
    assert stop.is_set()


def test_agy_driver_fatal_error_stops_immediately(tmp_path: Path):
    from ncte.errors import NCTEError

    q = TaskQueue(tmp_path)
    q.put(stage="translate", model="agent/model",
          messages=[{"role": "system", "content": "r"}, {"role": "user", "content": "{}"}],
          schema=None, id_codes={})
    done = threading.Event()
    stop = threading.Event()
    slept: list[float] = []
    calls = {"n": 0}

    def auth_error_session(workspace: Path, *, model: str, phase: str, max_tasks: int, stop: threading.Event,
                           scene_id=None, cwd=None):
        calls["n"] += 1
        return {"status": "ERROR", "error": "401 not logged in"}

    with pytest.raises(NCTEError, match="not logged in"):
        agy_driver.drive_queue(
            tmp_path, model="gemini-4-hydrogen-medium", engine_done=done, stop=stop,
            session_fn=auth_error_session, sleep_fn=slept.append,
        )
    assert calls["n"] == 1
    assert slept == []
    assert stop.is_set()


def test_cli_agent_agy_resume_option(tmp_path: Path, monkeypatch):
    from typer.testing import CliRunner

    from ncte.agent import runner as agent_runner
    from ncte.cli import app

    ws = tmp_path / "ws"
    TaskQueue(ws).set_state(run_id="r_test123")
    seen: dict[str, object] = {}

    def fake_serve(workspace, epub=None, **kwargs):
        seen["workspace"] = workspace
        seen["epub"] = epub
        seen.update(kwargs)
        return {"status": "completed"}

    monkeypatch.setattr(agent_runner, "serve", fake_serve)
    monkeypatch.setattr(agy_driver, "drive_queue", lambda *a, **kw: [{"phase": "translate"}])
    res = CliRunner().invoke(app, ["agent", "agy", "-w", str(ws), "--resume"])
    assert res.exit_code == 0, res.output
    assert seen["run_id"] == "r_test123"
    assert seen["epub"] is None
    out = json.loads(res.output)
    assert out["run"]["status"] == "completed" and out["sessions"] == 1

    # Missing EPUB without --resume errors cleanly
    res2 = CliRunner().invoke(app, ["agent", "agy", "-w", str(ws)])
    assert res2.exit_code != 0

    # --resume with no run in workspace errors cleanly
    ws_empty = tmp_path / "empty"
    res3 = CliRunner().invoke(app, ["agent", "agy", "-w", str(ws_empty), "--resume"])
    assert res3.exit_code != 0
