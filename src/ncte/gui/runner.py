"""Translation runs started from the web UI (ADR-034).

One run at a time, in a background thread with its own database connections (the server keeps answering while it
works). The person chooses nothing technical: the configured model and reasoning effort are used, and the budget is
set automatically from the dry-run estimate (×2) as a guard against runaway cost — when it is reached the page asks
whether to continue, showing what was spent and what is still left.
"""

from __future__ import annotations

import json
import os
import threading
from collections import deque
from collections.abc import Callable
from typing import Any

from ..config import Config
from ..errors import NCTEError

# the budget is the upper estimate (every step at its costliest rate seen, plus a margin) and a little more: a guard
# against runaway cost, not a forecast — normal variation stays under it
BUDGET_FACTOR = 1.1
MIN_BUDGET_USD = 0.5
# what the person sees, in pipeline order (context mode reads the whole book before translating)
STAGES = [("read", "讀", ("scene_analyze", "memory_update")), ("verify", "覆核", ("verify", "gender_gaps")),
          ("cast", "人物關係與印象", ("relations", "impressions", "house_style")),
          ("terms", "術語", ("terms",)), ("naming", "定名", ("naming",)), ("translate", "翻譯", ("translate",)), ("review", "審稿", ("review",)),
          ("false_friends", "同形詞", ("false_friends",)),
          ("consistency", "全書統一", ("consistency",)),
          ("proofread", "對照校稿", ("proofread",)),
          ("reader", "讀者檢查", ("reader",))]
DONE = ("succeeded", "skipped", "needs_review", "failed", "blocked", "partial")  # finished, not all succeeded


def default_client(cfg: Config) -> Any:
    from ..cli import make_client

    return make_client(cfg)


class Runner:
    def __init__(self, cfg: Config, client_factory: Callable[[Config], Any] | None = None, *, client: str = "openrouter",
                 agy_session_fn: Callable[..., dict[str, Any]] | None = None):
        self.cfg = cfg
        self.client_factory = client_factory or default_client
        self.client = client  # recorded on the run ("fake" in tests)
        self.agy_session_fn = agy_session_fn
        self._left: dict[str, float] = {}
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.orch: Any = None
        self._stop: threading.Event | None = None
        self.run_id: str | None = None
        self.book_id: str | None = None
        self.error: str | None = None
        self.log: deque[str] = deque(maxlen=200)
        self.extract: dict[str, Any] | None = None  # the official names being taken, or the last time they were

    @property
    def busy(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def make_client(self, cfg: Config) -> Any:
        """The run's client; one that waits (the Claude plan, a usage limit reached) says so in the page's log."""
        client = self.client_factory(cfg)
        if hasattr(client, "log") and client.log is None:
            client.log = self.log.append
        return client

    # ------------------------------------------------------------ estimate / start / continue / pause
    def options(self, budget: float, *, read_only: bool = False) -> Any:
        from ..translation.orchestrator import RunOptions

        return RunOptions(mode="context", model=self.cfg.openrouter.model, budget_usd=budget,
                          client="fake" if self.client == "fake" else self.cfg.openrouter.provider,
                          read_only=read_only)

    def estimate(self, ws: Any, ref: str) -> dict[str, Any]:
        from ..translation.dryrun import dry_run

        conn, book = ws.open_book(ref)
        history = [ws.series_conn(r[0]) for r in ws.lib.execute("SELECT id FROM series").fetchall()]
        if self.cfg.openrouter.provider == "agy_agent":
            from ..agent.client import AgentClient
            from ..agent.tasks import TaskQueue
            from ..cli import with_routes

            est_client: Any = with_routes(self.cfg, AgentClient(TaskQueue(ws.root), model_id=self.cfg.openrouter.model))
        else:
            est_client = self.client_factory(self.cfg)
        plan = dry_run(conn, self.cfg, book, self.options(self.cfg.openrouter.per_book_budget_usd),
                       est_client, log=lambda m: None, history=history)
        return estimate_view(plan, self.cfg.openrouter.provider)

    def start(self, ws: Any, ref: str, *, read_only: bool = False) -> str:
        from ..translation.orchestrator import create_run

        with self.lock:
            if self.busy:
                raise NCTEError("另一本書正在翻譯，請等它完成或先暫停")
            conn, book = ws.open_book(ref)
            _not_elsewhere(conn)
            budget = 1e9 if self.cfg.openrouter.provider == "agy_agent" else self.estimate(ws, ref)["budget_usd"]
            rid = create_run(conn, self.cfg, book, self.options(budget, read_only=read_only))
            self._launch(rid, book.id)
            return rid

    def resume(self, ws: Any, run_id: str, budget: float | None = None) -> str:
        import json

        from ..memory.db import Transaction

        with self.lock:
            if self.busy:
                raise NCTEError("另一本書正在翻譯，請等它完成或先暫停")
            conn = ws.find_run(run_id)
            _not_elsewhere(conn)
            row = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if budget is not None:
                from ..translation.orchestrator import record_event

                record_event(conn, run_id, "budget", "gui", old=row["budget_usd"], new=budget)
                data = json.loads(row["config_json"])
                data["_run_options"]["budget_usd"] = budget
                with Transaction(conn):
                    conn.execute("UPDATE runs SET budget_usd=?, config_json=? WHERE id=?",
                                 (budget, json.dumps(data, ensure_ascii=False), run_id))
            self._left.pop(run_id, None)
            self._launch(run_id, row["book_id"])
            return run_id

    def extract_official(self, ws: Any, ref: str) -> dict[str, Any]:
        """Takes the official names from the aligned paragraphs in the background: a whole book is some sixty requests
        (and may wait for a plan's limit), so the page is told how far it is and can stop it (``pause``)."""
        with self.lock:
            if self.busy:
                raise NCTEError("翻譯進行中，完成或暫停後再抽取官方譯名")
            conn, book = ws.open_book(ref)
            _not_elsewhere(conn)
            stop = threading.Event()
            self.run_id, self.book_id, self.error, self.orch, self._stop = None, book.id, None, None, stop
            self.log.clear()
            self.extract = {"book_id": book.id, "running": True, "stopped": False, "done": 0, "total": 0,
                            "result": None, "error": None}
            self.thread = threading.Thread(target=self._extract, args=(book.id, self.extract, stop), daemon=True,
                                           name=f"ncte-official-{book.id}")
            self.thread.start()
            return dict(self.extract)

    def _extract(self, book_id: str, state: dict[str, Any], stop: threading.Event) -> None:
        from ..analysis.official import extract_official_naming
        from ..workspace import Workspace

        ws = Workspace(self.cfg)
        try:
            conn, book = ws.open_book(book_id)
            state["result"] = extract_official_naming(
                conn, self.cfg, book, self.make_client(self.cfg), log=self.log.append, stop=stop.is_set,
                progress=lambda done, total: state.update(done=done, total=total))
        except Exception as exc:  # shown on the page
            from ..config import get_api_key, redact

            state["error"] = redact(f"{type(exc).__name__}: {exc}", get_api_key())
        finally:
            state["running"], state["stopped"] = False, stop.is_set()
            self._stop = None
            ws.close()

    def pause(self) -> bool:
        """Stops after the request in flight (scenes and batches are never cut in half)."""
        if self.busy and (self.orch is not None or self._stop is not None):
            if self.orch is not None:
                self.orch._stop_reason = "interrupted"
            if self._stop is not None:
                self._stop.set()
            self.log.append("暫停中：等目前這個請求完成…")
            return True
        return False

    def _launch(self, run_id: str, book_id: str) -> None:
        self.run_id, self.book_id, self.error, self.orch, self._stop = run_id, book_id, None, None, None
        self.log.clear()
        self.thread = threading.Thread(target=self._work, args=(run_id,), daemon=True, name=f"ncte-{run_id}")
        self.thread.start()

    def _work(self, run_id: str) -> None:
        from ..library import resolve_book
        from ..translation.context_pipeline import ContextOrchestrator
        from ..translation.orchestrator import Orchestrator, load_run
        from ..workspace import Workspace

        ws = Workspace(self.cfg)  # connections of its own: the server thread keeps reading
        driver_thread: threading.Thread | None = None
        queue: Any = None
        engine_done = threading.Event()
        driver_err: list[BaseException] = []
        try:
            conn = ws.find_run(run_id)
            row, cfg, opts = load_run(conn, run_id)
            cfg.app.workspace = str(self.cfg.workspace)
            cls = ContextOrchestrator if opts.mode == "context" else Orchestrator
            if opts.client == "agy_agent" and self.client != "fake":
                from ..agent import agy_driver
                from ..agent.client import AgentClient
                from ..agent.tasks import TaskQueue
                from ..cli import with_routes

                stop_ev = threading.Event()
                self._stop = stop_ev
                queue = TaskQueue(ws.root)
                queue.drop_open()
                # the sessions ask whether anyone still puts tasks: without this each stopped at the first gap
                queue.set_state(run_id=run_id, book_id=row["book_id"], status="running", pid=os.getpid(), source="gui",
                                error=None)
                client: Any = with_routes(cfg, AgentClient(queue, model_id=cfg.openrouter.model, stop=stop_ev.is_set),
                                          self.log.append)
                session_fn = self.agy_session_fn or agy_driver.run_agy_session

                def drive() -> None:
                    try:
                        n_workers = max(1, cfg.openrouter.max_concurrency) if self.agy_session_fn is None else 1
                        agy_driver.drive_queue(ws.root, model=cfg.openrouter.agy_agent_model,
                                               engine_done=engine_done, stop=stop_ev,
                                               log=self.log.append, session_fn=session_fn,
                                               workers=n_workers)
                    except BaseException as exc:
                        driver_err.append(exc)
                        stop_ev.set()

                driver_thread = threading.Thread(target=drive, daemon=True, name=f"ncte-agy-{run_id}")
                driver_thread.start()
            else:
                client = self.make_client(cfg)
            self.orch = cls(conn, cfg, client, resolve_book(conn, row["book_id"]), run_id, opts,
                            log=self.log.append)
            self.orch.lock_source = "gui"
            self.orch.run()
        except Exception as exc:  # shown on the page; the run stays resumable
            from ..config import get_api_key, redact

            self.error = redact(f"{type(exc).__name__}: {exc}", get_api_key())
        finally:
            engine_done.set()
            if queue is not None:
                queue.set_state(status="error" if self.error else "stopped", pid=None)
            if driver_thread is not None:
                driver_thread.join(timeout=10)
            if driver_err and not self.error:
                from ..config import get_api_key, redact

                self.error = redact(f"{type(driver_err[0]).__name__}: {driver_err[0]}", get_api_key())
            self._stop = None
            ws.close()

    # ------------------------------------------------------------ progress
    def progress(self, ws: Any, conn: Any, book_id: str) -> dict[str, Any]:
        from ..translation.orchestrator import run_plan_usd, run_spent

        # the latest run that translates (a review-only or gender-scan pass is not "the translation")
        row = conn.execute("SELECT r.* FROM runs r WHERE r.book_id=? AND EXISTS (SELECT 1 FROM jobs j WHERE j.run_id=r.id "
                           "AND j.stage='translate') ORDER BY r.started_at DESC LIMIT 1", (book_id,)).fetchone() or \
            conn.execute("SELECT * FROM runs WHERE book_id=? AND mode!='official_extract' ORDER BY started_at DESC LIMIT 1",
                         (book_id,)).fetchone()
        if self.busy and self.book_id == book_id and self.run_id:  # whatever is running now is what the page shows
            row = conn.execute("SELECT * FROM runs WHERE id=?", (self.run_id,)).fetchone() or row
        if row is None:
            extracting = bool(self.extract and self.extract["running"])
            return {"run": None, "busy": self.busy and self.book_id == book_id and not extracting,
                    "other_busy": self.busy and not extracting, "extracting": extracting}
        live = self.busy and self.run_id == row["id"]
        status = row["status"]
        elsewhere = None
        if not live:
            from ..translation.run_lock import SOURCES, holder

            if (owner := holder(conn)) is not None:  # the CLI (or another page) is working on this series
                elsewhere = {"source": SOURCES.get(str(owner.get("source")), "另一個程序"), "pid": owner.get("pid"),
                             "run_id": owner.get("run_id"), "since": owner.get("since")}
                if owner.get("run_id") == row["id"]:
                    status = "running_elsewhere"
            elif status == "running":
                status = "interrupted"  # the program was closed mid-run: resumable
        counts: dict[str, dict[str, int]] = {}
        for r in conn.execute("SELECT stage, status, COUNT(*) n FROM jobs WHERE run_id=? GROUP BY 1,2", (row["id"],)):
            counts.setdefault(r["stage"], {})[r["status"]] = r["n"]
        stages = []
        for key, label, names in STAGES:
            total = sum(n for s in names for n in counts.get(s, {}).values())
            if not total:
                continue
            done = sum(counts.get(s, {}).get(st, 0) for s in names for st in DONE)
            failed = sum(counts.get(s, {}).get("failed", 0) for s in names)
            stages.append({"key": key, "label": label, "done": done, "total": total, "failed": failed})
        spent, _ = run_spent(conn, row["id"])
        left = None
        if status == "budget_exhausted":  # what the rest would cost, from the same estimate as before the start
            if row["id"] not in self._left:
                try:
                    self._left[row["id"]] = self.estimate(ws, book_id)["estimate_usd"]
                except Exception:
                    self._left[row["id"]] = 0.0
            left = self._left[row["id"]]
        run_opts = json.loads(row["config_json"]).get("_run_options") or {}
        provider = run_opts.get("client")
        unanswered = 0  # paragraphs proofreading left without a verdict: continuing asks only them (ADR-098)
        if (pj := conn.execute("SELECT checkpoint_json FROM jobs WHERE run_id=? AND stage='proofread' AND "
                               "status='partial'", (row["id"],)).fetchone()) is not None:
            from ..translation.context_pipeline import _unanswered

            unanswered = sum(map(len, _unanswered(json.loads(pj["checkpoint_json"] or "{}"))))
        # items whose request failed in a step after reading (or the same-form words): continuing asks only them (ADR-102)
        unasked = sum(len(json.loads(r[0] or "{}").get("unasked_ids") or []) for r in conn.execute(
            "SELECT checkpoint_json FROM jobs WHERE run_id=? AND status='partial' AND stage!='proofread'", (row["id"],)))
        extracting = bool(self.extract and self.extract["running"])
        return {"run": {"id": row["id"], "status": status, "budget_usd": row["budget_usd"], "spent_usd": round(spent, 4),
                        "left_usd": left, "model": row["model"], "started_at": row["started_at"], "provider": provider,
                        "read_only": bool(run_opts.get("read_only")),
                        "plan_usd": round(run_plan_usd(conn, [row["id"]]), 2), "unanswered": unanswered, "unasked": unasked},
                "stages": stages, "busy": live, "other_busy": (self.busy and not live and not extracting) or elsewhere is not None,
                "extracting": extracting, "elsewhere": elsewhere,
                "log": list(self.log)[-8:] if live or self.run_id == row["id"] else [],
                "error": self.error if self.run_id == row["id"] else None}


def estimate_view(plan: Any, provider: str) -> dict[str, Any]:
    """What the page shows before a run. On the Claude plan nothing is billed: from earlier runs' list-price
    equivalents it says what the run would cost at list price (``plan_low_usd``–``plan_high_usd``); with no history
    for every step it says nothing about money."""
    calibrated = bool(plan.stage_estimates) and all(e["from"] != "token model" for e in plan.stage_estimates.values())
    out = {"units": plan.units_to_translate, "cached": plan.units_cached, "estimate_usd": round(plan.estimate_usd, 2),
           "calibrated": calibrated, "low_usd": round(plan.estimate_usd, 2),
           "high_usd": round(plan.estimate_high_usd, 2), "budget_usd": budget_for(plan.estimate_high_usd),
           "model": plan.model, "reasoning_effort": plan.reasoning_effort, "provider": provider}
    if provider == "claude" and calibrated and plan.estimate_usd > 0:
        out["plan_low_usd"], out["plan_high_usd"] = round(plan.estimate_usd, 2), round(plan.estimate_high_usd, 2)
    return out


def budget_for(estimate: float) -> float:
    return round(max(MIN_BUDGET_USD, estimate * BUDGET_FACTOR), 2)


def _not_elsewhere(conn: Any) -> None:
    """Refuse before any change when another program (the CLI) is working on this series."""
    from ..translation.run_lock import RunLocked, holder

    if (owner := holder(conn)) is not None:
        raise RunLocked(owner)
