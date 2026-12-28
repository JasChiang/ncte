"""Antigravity Translation Agent driver (ADR-118).

Runs the unmodified official ``agy -p`` agent (preserving its full native agent environment, skills and ``ncte``
MCP tools — never stripping tools or acting as a raw model proxy) in phase-scoped sessions so reading, post-read
organisation, translation and checking each run in a clean, bounded context while NCTE's engine owns book memory,
spoiler visibility, schema validation and programmatic QA.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..errors import NCTEError
from ..llm.agy_cli import BAD_COMMAND, NOT_LOGGED_IN, USAGE_LIMIT, plan_usage
from .tasks import TaskQueue

MAX_TASKS_PER_SESSION = 12
SESSION_TIMEOUT_SECONDS = 900  # 15 minutes per phase-scoped Translation Agent session
MAX_EMPTY_SESSIONS = 2
DEFAULT_RETRY_WAITS: tuple[float, ...] = (30.0, 60.0, 120.0)
QUOTA_FALLBACK_WAIT = 600.0
NEARLY_USED = 0.9  # share of a plan window after which a quota message is about that window
# a session without a task for this long no longer counts as the one that will take the next (it may hang); the usual
# gap between an answer and the next claim, and a session's start, are well under it
IDLE_SECONDS = 45.0

# what a session may do (ADR-120): answer tasks, and read the two folders its tasks are in. The book's text is in
# front of the agent, so an instruction hidden in a book must find nothing to work with: no shell, no writing, no web,
# and none of NCTE's tools that start, stop or write out a book.
SESSION_TOOLS = ("ncte_next_task", "ncte_submit", "ncte_check_draft", "ncte_status")
CLOSED_TOOLS = ("ncte_start", "ncte_stop", "ncte_resume", "ncte_export", "ncte_official_import")
PRIVATE_FOLDERS = ("~/.ssh", "~/.aws", "~/.gnupg", "~/.config", "~/.claude", "~/.codex")
SKILL = Path(__file__).resolve().parents[3] / "skills" / "ncte-translate" / "SKILL.md"

_PHASE_OF: dict[str, str] = {
    "scene_windows": "read",
    "scene_analyze": "read",
    "memory_update": "read",
    "scene_read": "read",
    "speaker_lookback": "read",
    "verify": "post_read",
    "gender_gaps": "post_read",
    "relations": "post_read",
    "impressions": "post_read",
    "house_style": "post_read",
    "terms": "post_read",
    "naming": "post_read",
    "translate": "translate",
    "review": "check",
    "confirm": "check",
    "false_friends": "check",
    "consistency": "check",
    "proofread": "proofread",
    "chinese_read": "chinese",  # sessions of its own: they must not have seen the source (ADR-124)
    "reader": "check",
    "fix_check": "check",
}

_PHASE_LABEL: dict[str, str] = {
    "read": "讀場景與建立記憶",
    "post_read": "讀後整理（覆核／關係／印象／體例／術語／定名）",
    "translate": "翻譯正文",
    "chinese": "只讀中文（校稿的第一步）",
    "proofread": "對照原文校稿",
    "check": "校稿與檢查",
}


# Finding what is wrong takes a session's whole attention: sessions that went on from stretch to stretch reported half
# as much as sessions started for a single stretch, with the same model, rules and text (ADR-124; one run of each)
ONE_TASK_PHASES = ("chinese", "proofread")


def phase_of(stage: str) -> str:
    return _PHASE_OF.get(stage.split(":", 1)[0], "other")


def agy_binary() -> str | None:
    return shutil.which(os.environ.get("NCTE_AGY_BIN") or "agy")


def mcp_registered(binary: str | None = None) -> bool | None:
    """Whether ``ncte`` appears in ``agy mcp list``; None if the check could not be run."""
    exe = binary or agy_binary()
    if not exe:
        return False
    try:
        proc = subprocess.run([exe, "mcp", "list"], capture_output=True, text=True, timeout=15)
        if proc.returncode != 0:
            return None
        for line in (proc.stdout or "").splitlines():
            parts = line.split()
            if parts and parts[0] == "ncte" and "disabled" not in parts[1:3]:
                return True
        return False
    except (OSError, subprocess.SubprocessError):
        return None


def agy_agent_status() -> dict[str, Any]:
    exe = agy_binary()
    mcp_ok = mcp_registered(exe) if exe else False
    return {"agy": exe, "mcp": mcp_ok, "ready": bool(exe) and (mcp_ok is not False)}


def session_settings(workspace: Path) -> dict[str, Any]:
    """agy's settings for one session (``--settings``; never saved). A denied rule wins over an allowed one, also over
    those in the user's own settings; what neither names is refused in headless mode."""
    root = TaskQueue(workspace).root
    env_files = dict.fromkeys(str(d / ".env") for d in (Path(__file__).resolve().parents[3], Path.cwd().resolve()))
    return {
        "allowNonWorkspaceAccess": False,
        "permissions": {
            "allow": [*(f"mcp(ncte/{t})" for t in SESSION_TOOLS),
                      f"read_file({root / 'rules'})", f"read_file({root / 'work'})"],
            "deny": ["command(*)", "write_file(*)", "read_url(*)", "execute_url(*)", "download_url(*)",
                     *(f"mcp(ncte/{t})" for t in CLOSED_TOOLS),
                     *(f"read_file({f})" for f in env_files),
                     *(f"read_file({Path(d).expanduser()})" for d in PRIVATE_FOLDERS)],
        },
    }


def session_args(exe: str, workspace: Path, *, model: str, prompt: str, timeout: int) -> list[str]:
    root = TaskQueue(workspace).root
    return [exe, "--model", model, "--sandbox", "--settings", json.dumps(session_settings(workspace), ensure_ascii=False),
            "--add-dir", str(root / "rules"), "--add-dir", str(root / "work"),
            "--print-timeout", f"{max(60, timeout)}s", "--output-format", "json", "-p", prompt]


def _phase_cap(phase: str, max_tasks: int) -> int:
    if phase == "translate":
        return min(max_tasks, 6)
    if phase == "read":
        return min(max_tasks, 8)
    if phase in ONE_TASK_PHASES:
        return 1
    return max_tasks


def session_prompt(workspace: Path, phase: str, *, scene_id: str | None = None,
                   max_tasks: int = MAX_TASKS_PER_SESSION, worker: str | None = None) -> str:
    """Concise prompt instructing unmodified ``agy`` to act as a phase-scoped Translation Agent (ADR-119)."""
    ws = str(workspace.resolve())
    label = _PHASE_LABEL.get(phase, phase)
    scope = f"phase `{phase}`" + (f", scene `{scene_id}`" if scene_id else "")
    next_args = f'workspace="{ws}", wait_seconds=5.0, compact=True, phase="{phase}"'
    if scene_id:
        next_args += f', scene_id="{scene_id}"'
    if worker:
        next_args += f', worker="{worker}"'
    submit_note = (
        f"   - Call `ncte_submit(workspace=\"{ws}\", task_id=..., output=...)` directly (for `translate` tasks it "
        "automatically validates schema, `unit_id` alignment, and blocking programmatic QA in one step); if "
        "`accepted` is false, fix every listed problem and resubmit.\n"
    )
    return (
        f"You are NCTE's Translation Agent working on {scope} ({label}) in workspace `{ws}`.\n"
        "Follow the `ncte-translate` skill and use the `ncte` MCP tools (`ncte_next_task`, `ncte_submit`) "
        "together with your native `read_file` tool:\n"
        f"1. Loop up to {max_tasks} tasks in this session:\n"
        f"   - Call `ncte_next_task({next_args})`.\n"
        "   - If `phase_done` is true, or if `task_id` is null and `engine_alive` is false, stop immediately.\n"
        "   - Read `rules_file` with `read_file` (you do NOT need to re-read the exact same `rules_file` path "
        "twice in this session), and read `input_file` and `schema_file` with `read_file`.\n"
        "   - Answer ONLY from the provided input (never leak spoilers or invent facts) with ONE valid JSON object "
        "matching the schema.\n"
        f"{submit_note}"
        "2. Stop cleanly once this scope is done, you hit the cap, or the run completes. "
        "Do not call `ncte_export`; briefly summarize how many tasks you submitted."
    )


def run_agy_session(workspace: Path, *, model: str, phase: str, scene_id: str | None = None,
                    binary: str | None = None, max_tasks: int = MAX_TASKS_PER_SESSION,
                    timeout: int = SESSION_TIMEOUT_SECONDS, stop: threading.Event | None = None,
                    cwd: Path | None = None, worker: str | None = None) -> dict[str, Any]:
    """Launch ONE unmodified ``agy -p`` Translation Agent session and wait for it (respecting ``stop``). It runs in an
    empty folder of its own, never in NCTE's (which holds ``.env``), and may do only what ``session_settings`` allows."""
    if cwd is None:
        with tempfile.TemporaryDirectory(prefix="ncte-agy-", ignore_cleanup_errors=True) as tmp:
            if SKILL.is_file():  # an installed copy may not have it: the prompt says all a session needs
                folder = Path(tmp) / ".agents" / "skills" / "ncte-translate"
                folder.mkdir(parents=True)
                shutil.copyfile(SKILL, folder / "SKILL.md")
            return run_agy_session(workspace, model=model, phase=phase, scene_id=scene_id, binary=binary,
                                   max_tasks=max_tasks, timeout=timeout, stop=stop, cwd=Path(tmp), worker=worker)
    exe = binary or agy_binary()
    if not exe:
        raise NCTEError("找不到 agy 指令；請先安裝並登入 Antigravity CLI。")
    prompt = session_prompt(workspace, phase, scene_id=scene_id, max_tasks=max_tasks, worker=worker)
    args = session_args(exe, workspace, model=model, prompt=prompt, timeout=timeout)
    # into files: a pipe nobody reads until the end holds some 64 KB, and a session that says more would wait forever
    with tempfile.TemporaryFile() as out_file, tempfile.TemporaryFile() as err_file:
        proc = subprocess.Popen(args, stdout=out_file, stderr=err_file, stdin=subprocess.DEVNULL, cwd=str(cwd.resolve()))
        started = time.monotonic()
        while proc.poll() is None:
            if stop is not None and stop.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                return {"status": "INTERRUPTED", "error": "stopped by user"}
            if time.monotonic() - started > timeout + 30:
                proc.kill()
                proc.wait()
                return {"status": "ERROR", "error": f"agy session timed out after {timeout}s"}
            time.sleep(0.3)
        for f in (out_file, err_file):
            f.seek(0)
        out, err = (f.read().decode("utf-8", errors="replace") for f in (out_file, err_file))
    try:
        data = json.loads(out) if out.strip() else {}
    except ValueError:
        data = {}
    if proc.returncode != 0 and not data.get("error"):
        data["error"] = (err or out or f"agy exited {proc.returncode}").strip()[:500]
        data.setdefault("status", "ERROR")
    if err and err.strip():  # agy names here a tool it refused for want of permission, and still ends well
        data["notice"] = err.strip()[-500:]
    return data


def _no_answer(res: dict[str, Any]) -> str:
    said = f"；agy 的訊息：{res['notice'][-300:]}" if res.get("notice") else ""
    return f"Antigravity Agent 沒有提交任何答案（請確認已執行 `agy mcp add ncte` 與登入狀態）{said}"


def _classify_error(res: dict[str, Any]) -> str:
    """``fatal`` (the run stops), ``quota`` (waits for the plan) or ``transient`` (tried again a few times). Codes are
    whole numbers (「resets in 1401s」 is no 401), and 「please try again」 alone says nothing about a quota."""
    msg = str(res.get("error") or "").lower()

    def says(tokens: tuple[str, ...]) -> bool:
        return any(re.search(rf"(?<!\d){t}(?!\d)", msg) if t.isdigit() else t in msg for t in tokens)

    if says(BAD_COMMAND):
        return "fatal"
    if says(tuple(t for t in USAGE_LIMIT if t != "try again")):
        return "quota"
    return "fatal" if says(NOT_LOGGED_IN) else "transient"


def _read_quota(binary: str | None, model: str) -> dict[str, Any] | None:
    exe = binary or agy_binary()
    if not exe:
        return None
    try:
        proc = subprocess.run([exe, "-p", "/quota", "--output-format", "json"],
                              capture_output=True, text=True, timeout=30)
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return None
        out = json.loads(proc.stdout)
        return plan_usage((out.get("command") or {}).get("data") or {}, model)
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        return None


def _quota_wait_seconds(binary: str | None, model: str, *, fallback: float = QUOTA_FALLBACK_WAIT) -> float:
    info = _read_quota(binary, model)
    if not info:
        return fallback
    windows = info.get("windows") or {}
    now = time.time()
    # only a window that is (nearly) used up is worth waiting for: with 8% of the five hours used, the message was about
    # something else that passes sooner
    candidates = [float(w["resets_at"]) for w in windows.values()
                  if isinstance(w, dict) and w.get("resets_at") and float(w.get("used") or 0) >= NEARLY_USED]
    future = sorted(ts - now for ts in candidates if 0 < ts - now <= 21600)
    if future:
        return max(30.0, future[0] + 30.0)
    return fallback


def _sleep_interruptible(seconds: float, stop: threading.Event, engine_done: threading.Event,
                         sleep_fn: Callable[[float], None] | None = None) -> None:
    if sleep_fn is not None:
        sleep_fn(seconds)
        return
    deadline = time.monotonic() + max(0.0, seconds)
    while not stop.is_set() and not engine_done.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(1.0, remaining))


def _accepts_worker(session_fn: Callable[..., dict[str, Any]]) -> bool:
    try:
        params = inspect.signature(session_fn).parameters
    except (TypeError, ValueError):
        return False
    return "worker" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def drive_queue(workspace: str | Path, *, model: str, engine_done: threading.Event,
                stop: threading.Event, log: Callable[[str], None] = lambda _: None,
                max_tasks_per_session: int = MAX_TASKS_PER_SESSION,
                session_fn: Callable[..., dict[str, Any]] = run_agy_session,
                cwd: Path | None = None,
                sleep_fn: Callable[[float], None] | None = None,
                quota_wait_fn: Callable[[str], float] | None = None,
                retry_waits: tuple[float, ...] = DEFAULT_RETRY_WAITS,
                workers: int = 1) -> list[dict[str, Any]]:
    """Run phase-scoped unmodified ``agy -p`` Translation Agent sessions until the engine finishes or ``stop`` is set.

    When ``workers > 1``, spawns up to ``workers`` concurrent sessions only when multiple unclaimed tasks exist,
    keeping worker claims isolated so parallel stages (translate, proofread, reader, post_read) overlap safely."""
    q = TaskQueue(workspace)
    ws_path = Path(workspace).expanduser().resolve()
    sessions: list[dict[str, Any]] = []
    empty_runs = 0
    consecutive_errors = 0
    pass_worker = _accepts_worker(session_fn)
    q.release_claims()

    def _call_session(phase: str, worker_id: str | None) -> dict[str, Any]:
        kw: dict[str, Any] = {
            "model": model,
            "phase": phase,
            "scene_id": None,
            "max_tasks": _phase_cap(phase, max_tasks_per_session),
            "stop": stop,
            "cwd": cwd,
        }
        if worker_id is not None and pass_worker:
            kw["worker"] = worker_id
        return session_fn(ws_path, **kw)

    def _answered_count() -> int:
        return len(list((q.root / "answers").glob("*.json")))

    if workers <= 1:
        while not engine_done.is_set() and not stop.is_set():
            pending = q.open_tasks()
            if not pending:
                time.sleep(0.25)
                continue
            first = q.load(pending[0])
            phase = phase_of(first.stage)
            answered_before = _answered_count()
            scope = f"「{_PHASE_LABEL.get(phase, phase)}」"
            log(f"Antigravity Translation Agent（{model}）：啟動{scope}工作對話…")
            res = _call_session(phase, None)
            q.release_claims()
            sessions.append({"phase": phase, "scene_id": None, **res})
            delta = _answered_count() - answered_before
            log(f"Antigravity Translation Agent：本輪完成 {delta} 題（status={res.get('status', 'ok')}）")
            if stop.is_set() or engine_done.is_set():
                break
            if delta > 0:
                empty_runs = 0
                consecutive_errors = 0
                continue
            has_error = res.get("status") == "ERROR" or bool(res.get("error"))
            if has_error:
                kind = _classify_error(res)
                err = res.get("error") or "Antigravity Agent 發生錯誤"
                if kind == "fatal":
                    stop.set()
                    raise NCTEError(f"Antigravity Translation Agent 停止：{err}")
                if kind == "quota":
                    wait = quota_wait_fn(model) if quota_wait_fn else _quota_wait_seconds(None, model)
                    log(f"Antigravity 額度暫時用盡，等待 {int(wait)} 秒後自動續跑…（{err[:160]}）")
                    _sleep_interruptible(wait, stop, engine_done, sleep_fn)
                    continue
                if consecutive_errors < len(retry_waits):
                    wait = retry_waits[consecutive_errors]
                    consecutive_errors += 1
                    log(f"Antigravity 暫時錯誤，等待 {int(wait)} 秒後重試（第 {consecutive_errors}/{len(retry_waits)} 次）：{err[:160]}")
                    _sleep_interruptible(wait, stop, engine_done, sleep_fn)
                    continue
                stop.set()
                raise NCTEError(f"Antigravity Translation Agent 停止：{err}")
            empty_runs += 1
            if empty_runs >= MAX_EMPTY_SESSIONS:
                err = _no_answer(res)
                stop.set()
                raise NCTEError(f"Antigravity Translation Agent 停止：{err}")
        return sessions

    lock = threading.Lock()
    running: dict[str, tuple[threading.Thread, str]] = {}  # worker_id -> (thread, phase)
    last_busy: dict[str, float] = {}  # worker_id -> when it was last seen with a task (or started)
    served: set[str] = set()  # worker_ids seen with a task: a session for one task takes no second one
    done_results: list[tuple[str, str, int, dict[str, Any]]] = []
    fatal_err: NCTEError | None = None
    pause_until = 0.0
    worker_seq = 0

    def _worker_body(worker_id: str, phase: str) -> None:
        before = _answered_count()
        try:
            res = _call_session(phase, worker_id)
        except BaseException as exc:  # pragma: no cover - defensive
            res = {"status": "ERROR", "error": f"{type(exc).__name__}: {exc}"}
        finally:
            q.release_claims(owner=worker_id)
        after = _answered_count()
        with lock:
            done_results.append((worker_id, phase, max(0, after - before), res))

    try:
        while not engine_done.is_set() and not stop.is_set():
            # Drain completed worker sessions
            with lock:
                finished = list(done_results)
                done_results.clear()
            for wid, phase, delta, res in finished:
                info = running.pop(wid, None)
                if info is not None:
                    info[0].join(timeout=1.0)
                if not running:
                    q.release_claims()
                sessions.append({"phase": phase, "scene_id": None, "worker": wid, **res})
                log(f"Antigravity Translation Agent [{wid}]：本輪完成 {delta} 題（status={res.get('status', 'ok')}）")
                if stop.is_set() or engine_done.is_set():
                    continue
                if delta > 0:
                    empty_runs = 0
                    consecutive_errors = 0
                    continue
                has_error = res.get("status") == "ERROR" or bool(res.get("error"))
                if has_error:
                    kind = _classify_error(res)
                    err = res.get("error") or "Antigravity Agent 發生錯誤"
                    if kind == "fatal":
                        fatal_err = NCTEError(f"Antigravity Translation Agent 停止：{err}")
                        stop.set()
                        break
                    if kind == "quota":
                        wait = quota_wait_fn(model) if quota_wait_fn else _quota_wait_seconds(None, model)
                        log(f"Antigravity 額度暫時用盡，等待 {int(wait)} 秒後自動續跑…（{err[:160]}）")
                        pause_until = max(pause_until, time.monotonic() + wait)
                        continue
                    if consecutive_errors < len(retry_waits):
                        wait = retry_waits[consecutive_errors]
                        consecutive_errors += 1
                        log(f"Antigravity 暫時錯誤，等待 {int(wait)} 秒後重試（第 {consecutive_errors}/{len(retry_waits)} 次）：{err[:160]}")
                        pause_until = max(pause_until, time.monotonic() + wait)
                        continue
                    fatal_err = NCTEError(f"Antigravity Translation Agent 停止：{err}")
                    stop.set()
                    break
                # nobody answered anything while it ran. Sessions that end at different times never leave a moment
                # without one, so each counts; while another is at work on a task, a few more are allowed
                empty_runs += 1
                at_work = bool(running.keys() & q.claim_owners())
                if empty_runs >= MAX_EMPTY_SESSIONS * workers * (2 if at_work else 1):
                    err = _no_answer(res)
                    fatal_err = NCTEError(f"Antigravity Translation Agent 停止：{err}")
                    stop.set()
                    break
            if fatal_err is not None or stop.is_set() or engine_done.is_set():
                break
            now_mono = time.monotonic()
            if pause_until > now_mono:
                _sleep_interruptible(min(1.0, pause_until - now_mono), stop, engine_done, sleep_fn)
                if sleep_fn is not None:
                    pause_until = 0.0
                continue
            # a session of the phase with nothing in hand takes the next task itself: another is started only for tasks
            # beyond those (steps that ask one question at a time stay in one session)
            for wid in running.keys() & q.claim_owners():
                last_busy[wid] = now_mono
                served.add(wid)
            if len(running) < workers:
                holding = q.claim_owners()
                idle = Counter(ph for w, (_, ph) in running.items()
                               if w not in holding and now_mono - last_busy[w] < IDLE_SECONDS
                               and not (ph in ONE_TASK_PHASES and w in served))
                for tid in q.open_unclaimed():
                    if len(running) >= workers:
                        break
                    try:
                        cand = q.load(tid)
                    except (OSError, ValueError):
                        continue
                    phase = phase_of(cand.stage)
                    if idle[phase] > 0:
                        idle[phase] -= 1
                        continue
                    worker_seq += 1
                    wid = f"w{(worker_seq - 1) % workers + 1}"
                    while wid in running:
                        worker_seq += 1
                        wid = f"w{(worker_seq - 1) % workers + 1}"
                    scope = f"「{_PHASE_LABEL.get(phase, phase)}」"
                    log(f"Antigravity Translation Agent（{model}）[{wid}]：啟動{scope}工作對話…")
                    t = threading.Thread(target=_worker_body, args=(wid, phase), daemon=True, name=f"ncte-agy-{wid}")
                    running[wid] = (t, phase)
                    served.discard(wid)
                    last_busy[wid] = now_mono
                    t.start()
            time.sleep(0.2)
    finally:
        for wid, (t, _) in list(running.items()):
            t.join(timeout=10.0)
            q.release_claims(owner=wid)
        with lock:
            for wid, phase, delta, res in done_results:
                sessions.append({"phase": phase, "scene_id": None, "worker": wid, **res})
                log(f"Antigravity Translation Agent [{wid}]：本輪完成 {delta} 題（status={res.get('status', 'ok')}）")
            done_results.clear()
        q.release_claims()
    if fatal_err is not None:
        raise fatal_err
    return sessions
