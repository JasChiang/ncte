"""MCP server: the `ncte agent` commands as tools any MCP-capable agent can call (needs the `agent` extra).

    claude mcp add ncte -- ncte mcp
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer
except ImportError as exc:  # pragma: no cover - depends on the optional extra
    raise SystemExit("the MCP server needs the `mcp` package: pip install 'ncte[agent]'") from exc

from . import runner
from .tasks import TaskQueue

server = MCPServer(
    name="ncte",
    instructions=(
        "Translate a Japanese EPUB into Taiwan Traditional Chinese with the NCTE engine, with you as its model. "
        "ncte_start once; then repeat: ncte_next_task → answer it exactly as its instructions say (one JSON object) "
        "→ ncte_submit; until ncte_next_task says the run is finished; then ncte_export. Each task is independent: "
        "judge only from its instructions and input (the engine keeps the book's memory for you); think at the "
        "task's `effort` when it gives one."),
)


@server.tool()
def ncte_start(epub_path: str, workspace: str, limit_units: int | None = None,
               read_only: bool = False) -> dict[str, Any]:
    """Import the EPUB into the workspace and start the engine in the background. Set read_only=True to build
    series memory (read, verify, relations, impressions, house style, terms, naming) without translating."""
    pid = runner.start_detached(workspace, Path(epub_path).expanduser().resolve(), limit=limit_units,
                                read_only=read_only)
    return {"started": True, "pid": pid, "read_only": read_only}


@server.tool()
def ncte_next_task(workspace: str, wait_seconds: float = 5.0, compact: bool = False,
                   phase: str | None = None, scene_id: str | None = None,
                   worker: str | None = None) -> dict[str, Any]:
    """Take the next task: stage, instructions (system prompt), input (JSON) and output schema.
    With ``compact=True``, returns file paths (rules_file, input_file, schema_file) so agents can read them via
    native file tools without repeating shared rules. With ``phase``/``scene_id``, stops cleanly with
    ``phase_done: True`` (without claiming) when no matching task is open and another phase/scene is waiting."""
    from .agy_driver import phase_of

    q = TaskQueue(workspace)
    deadline = time.monotonic() + max(0.0, min(wait_seconds, 30.0))
    while True:
        if scene_id is not None:
            nxt = q.peek_next()
            if nxt is not None:
                nphase = phase_of(nxt.stage)
                if (phase is not None and nphase != phase) or nxt.scene_id != scene_id:
                    return {"task_id": None, "phase_done": True, "next_phase": nphase,
                            "next_scene_id": nxt.scene_id, "engine_alive": True}
        t = q.claim_next(phase=phase, scene_id=scene_id, owner=worker)
        if t is not None:
            return t.for_agent_files() if compact else t.for_agent()
        if phase is not None and scene_id is None:
            nxt = q.peek_next()
            if nxt is not None:
                nphase = phase_of(nxt.stage)
                if nphase != phase:
                    return {"task_id": None, "phase_done": True, "next_phase": nphase,
                            "next_scene_id": nxt.scene_id, "engine_alive": True}
        st = runner.status(workspace)
        if not st.get("engine_alive", False) or time.monotonic() >= deadline:
            return {"task_id": None, "status": st.get("status"), "run_status": st.get("run_status"),
                    "engine_alive": st.get("engine_alive", False)}
        time.sleep(0.2)


@server.tool()
def ncte_check_draft(workspace: str, task_id: str, output: str) -> dict[str, Any]:
    """Self-check a draft JSON answer (schema, unit_id alignment & programmatic QA) before calling ncte_submit.
    Does not consume the task or record the answer."""
    return TaskQueue(workspace).check_draft(task_id, output)


@server.tool()
def ncte_submit(workspace: str, task_id: str, output: str, check_qa: bool = True) -> dict[str, Any]:
    """Submit the answer (one JSON object as text). For ``translate`` tasks, validates schema, ``unit_id``
    alignment and blocking programmatic QA in one step when ``check_qa=True``."""
    problems = TaskQueue(workspace).submit(task_id, output, check_qa=check_qa)
    return {"accepted": not problems, "problems": problems}


@server.tool()
def ncte_status(workspace: str) -> dict[str, Any]:
    """The run's state, open tasks and the engine's last log lines."""
    return runner.status(workspace)


@server.tool()
def ncte_export(workspace: str, output_path: str) -> dict[str, Any]:
    """Rebuild the translated EPUB."""
    return runner.export(workspace, output_path)


@server.tool()
def ncte_stop(workspace: str) -> dict[str, Any]:
    """Stop the engine at its next checkpoint (ncte_resume continues)."""
    return {"stopped": runner.stop(workspace)}


@server.tool()
def ncte_resume(workspace: str) -> dict[str, Any]:
    """Continue the workspace's run after a stop."""
    rid = TaskQueue(workspace).state().get("run_id")
    if not rid:
        return {"resumed": None, "error": "no run in this workspace"}
    return {"resumed": rid, "pid": runner.start_detached(workspace, run_id=rid)}


@server.tool()
def ncte_official_import(workspace: str, zh_epub_path: str) -> dict[str, Any]:
    """Align an official Traditional Chinese EPUB to the workspace's current book and capture voice examples."""
    from ..analysis.official import align_official_epub
    from ..workspace import Workspace

    st = TaskQueue(workspace).state()
    bid = st.get("book_id")
    if not bid:
        return {"error": "no book in this workspace yet; call ncte_start first"}
    ws = Workspace(runner.engine_config(workspace))
    try:
        conn, book = ws.open_book(bid)
        return align_official_epub(conn, book.id, Path(zh_epub_path).expanduser().resolve())
    finally:
        ws.close()


@server.tool()
def ncte_official_status(workspace: str) -> dict[str, Any]:
    """Return official edition alignment, glossary, address and voice example counts for the workspace's book."""
    from ..analysis.official import official_status
    from ..workspace import Workspace

    st = TaskQueue(workspace).state()
    bid = st.get("book_id")
    if not bid:
        return {"aligned": False, "error": "no book in this workspace yet"}
    ws = Workspace(runner.engine_config(workspace))
    try:
        conn, book = ws.open_book(bid)
        return official_status(conn, book.id)
    finally:
        ws.close()


def main() -> None:
    server.run("stdio")


if __name__ == "__main__":
    main()
