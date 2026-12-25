"""The task queue between the engine and an agent that answers for it (provider ``agent``, ADR-062).

The run does not call a model. Every request it would send becomes a task file; the agent (Claude Code, Codex, any
agent with the skill or the MCP server) takes the next task, answers it as the model, and submits the answer.
The engine waits for the answer, checks it the way it checks any model answer, and goes on.

Layout under ``<workspace>/agent/``::

    ids/<id>            the id taken (created exclusively, so two requests at once never share one)
    tasks/<id>.json     what the engine asks: stage, instructions (system prompt), input (the request's JSON)
    claims/<id>         taken by an agent (a claim older than ``RECLAIM_SECONDS`` is free again)
    answers/<id>.json   the agent's answer, checked against the stage's schema before it is written
    state.json          the run this workspace is serving
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

RECLAIM_SECONDS = 1800
_FENCE = re.compile(r"^\s*```(?:json)?\s*\n(.*?)\n\s*```\s*$", re.S)


def _write(path: Path, data: str) -> None:
    """Atomic: a reader never sees half a file."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(data, encoding="utf-8")
    os.replace(tmp, path)


def strip_fence(text: str) -> str:
    m = _FENCE.match(text)
    return m.group(1) if m else text.strip()


def _claim_info(claim: Path) -> tuple[float, str]:
    """Read (timestamp, owner) from a claim file; compatible with legacy timestamp-only files."""
    try:
        lines = claim.read_text(encoding="utf-8").splitlines()
        taken = float(lines[0]) if lines else 0.0
        owner = lines[1].strip() if len(lines) > 1 else ""
        return taken, owner
    except (OSError, ValueError):
        return 0.0, ""


def _claim_text(now: float, owner: str | None) -> str:
    return f"{now}\n{owner}" if owner else str(now)


_PH_TOKEN_RE = re.compile(r"⟦(/?)(\d+)(/?)⟧")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _extract_scene_id(user_text: str) -> str | None:
    try:
        data = json.loads(user_text)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    sid = data.get("scene_id")
    if isinstance(sid, str) and sid:
        return sid
    scene = data.get("scene")
    if isinstance(scene, dict) and isinstance(scene.get("scene_id"), str) and scene["scene_id"]:
        return scene["scene_id"]
    return None


def _inline_map_from_source(source: str) -> dict[int, Any]:
    """Reconstruct minimal ``InlineSpec`` entries from placeholder tokens inside ``source`` for draft QA: which one
    each is inside of too (⟦1⟧⟦2⟧重要⟦/2⟧な話⟦/1⟧), as the engine checks it."""
    from ..epub.units import InlineSpec

    out: dict[int, Any] = {}
    inside: list[int] = []
    for m in _PH_TOKEN_RE.finditer(source):
        n, void = int(m.group(2)), bool(m.group(3))
        if m.group(1):
            if n in inside:
                del inside[inside.index(n):]
            continue
        if n not in out:
            out[n] = InlineSpec(n=n, kind="element", tag="span", attrib={}, void=void, parent=inside[-1] if inside else 0)
        if not void:
            inside.append(n)
    return out


@dataclass
class Task:
    id: str
    stage: str
    instructions: str
    input: str
    schema: dict[str, Any] | None
    model: str
    id_codes: dict[str, str]
    created: float
    effort: str | None = None  # the step's reasoning level (ncte's per-step setting), None = the model's default
    scene_id: str | None = None
    rules_file: str | None = None
    input_file: str | None = None
    schema_file: str | None = None

    def for_agent(self) -> dict[str, Any]:
        """What the agent needs to answer (no internal ids)."""
        return {"task_id": self.id, "stage": self.stage, "effort": self.effort, "instructions": self.instructions,
                "input": self.input, "output_schema": self.schema}

    def for_agent_files(self) -> dict[str, Any]:
        """Compact file-backed task pointer so native agents read rules/input via ``read_file`` (ADR-119)."""
        out: dict[str, Any] = {
            "task_id": self.id,
            "stage": self.stage,
            "scene_id": self.scene_id,
            "effort": self.effort,
            "rules_file": self.rules_file,
            "input_file": self.input_file,
            "schema_file": self.schema_file,
        }
        try:
            data = json.loads(self.input)
            if isinstance(data, dict) and isinstance(data.get("units"), list):
                out["unit_count"] = len(data["units"])
        except (ValueError, TypeError):
            pass
        return out


class TaskQueue:
    def __init__(self, workspace: str | Path):
        self.root = Path(workspace).expanduser().resolve() / "agent"
        for d in ("ids", "tasks", "claims", "answers", "work", "rules"):
            (self.root / d).mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ engine side
    def put(self, *, stage: str, model: str, messages: list[dict[str, str]], schema: dict[str, Any] | None,
            id_codes: dict[str, str], effort: str | None = None) -> str:
        tid = self._new_id()
        system = "\n".join(m["content"] for m in messages if m["role"] == "system")
        user = "\n".join(m["content"] for m in messages if m["role"] == "user")
        scene_id = _extract_scene_id(user)
        safe_stage = _SAFE_NAME_RE.sub("_", stage).strip("_") or "task"
        rules_hash = hashlib.sha256(system.encode("utf-8")).hexdigest()[:12]
        rules_path = self.root / "rules" / f"{safe_stage}_{rules_hash}.md"
        if not rules_path.exists():
            _write(rules_path, system)
        input_path = self.root / "work" / f"{tid}.input.json"
        try:
            pretty_input = json.dumps(json.loads(user), ensure_ascii=False, indent=2)
        except (ValueError, TypeError):
            pretty_input = user
        _write(input_path, pretty_input)
        schema_path: Path | None = None
        if schema is not None:
            schema_path = self.root / "work" / f"{tid}.schema.json"
            _write(schema_path, json.dumps(schema, ensure_ascii=False, indent=2))
        _write(self.root / "tasks" / f"{tid}.json", json.dumps(
            {"id": tid, "stage": stage, "model": model, "instructions": system, "input": user, "schema": schema,
             "id_codes": id_codes, "created": time.time(), "effort": effort, "scene_id": scene_id,
             "pid": os.getpid(),
             "rules_file": str(rules_path), "input_file": str(input_path),
             "schema_file": str(schema_path) if schema_path else None}, ensure_ascii=False))
        return tid

    def _new_id(self) -> str:
        """The engine sends several requests at once: an id is taken by creating ``ids/<id>`` exclusively."""
        n = len(list((self.root / "tasks").glob("*.json"))) + 1
        while True:
            tid = f"t{n:05d}"
            if not (self.root / "tasks" / f"{tid}.json").exists():
                try:
                    os.close(os.open(self.root / "ids" / tid, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                    return tid
                except FileExistsError:
                    pass
            n += 1

    def wait(self, tid: str, *, poll: float = 0.5, timeout: float | None = None,
             stop: Any = None) -> str:
        """The answer's text once submitted. ``stop()`` returning true ends the wait (the run is being stopped)."""
        path = self.root / "answers" / f"{tid}.json"
        start = time.monotonic()
        while not path.exists():
            if stop is not None and stop():
                raise InterruptedError(f"stopped while waiting for {tid}")
            if timeout is not None and time.monotonic() - start > timeout:
                raise TimeoutError(f"no answer to {tid} within {timeout:.0f}s")
            time.sleep(poll)
        return str(json.loads(path.read_text(encoding="utf-8"))["text"])

    # ------------------------------------------------------------ agent side
    def load(self, tid: str) -> Task:
        d = json.loads((self.root / "tasks" / f"{tid}.json").read_text(encoding="utf-8"))
        return Task(d["id"], d["stage"], d["instructions"], d["input"], d.get("schema"), d.get("model", ""),
                    d.get("id_codes") or {}, d.get("created", 0.0), d.get("effort"),
                    d.get("scene_id"), d.get("rules_file"), d.get("input_file"), d.get("schema_file"))

    def open_tasks(self) -> list[str]:
        """Tasks with no answer yet, oldest first."""
        answered = {p.stem for p in (self.root / "answers").glob("*.json")}
        return sorted(p.stem for p in (self.root / "tasks").glob("*.json") if p.stem not in answered)

    def open_unclaimed(self, *, now: float | None = None) -> list[str]:
        """Open tasks not currently held by an active claim."""
        now = time.time() if now is None else now
        return [tid for tid in self.open_tasks() if not self._is_claimed(tid, now)]

    def claim_owners(self, *, now: float | None = None) -> set[str]:
        """Who is answering an open task at the moment."""
        now = time.time() if now is None else now
        return {_claim_info(self.root / "claims" / tid)[1] for tid in self.open_tasks() if self._is_claimed(tid, now)}

    def drop_open(self) -> int:
        """Remove the unanswered tasks nobody waits for any more. For the start of a run: only the process that asked
        waits for an answer, so what a stopped one left open (maybe of another book: the page's books share one queue)
        would be answered for nobody. A task of another process still running stays. The ids stay taken."""
        left = [tid for tid in self.open_tasks() if not self._awaited(tid)]
        for tid in left:
            for p in (self.root / "tasks" / f"{tid}.json", self.root / "claims" / tid,
                      self.root / "work" / f"{tid}.input.json", self.root / "work" / f"{tid}.schema.json"):
                p.unlink(missing_ok=True)
        return len(left)

    def _awaited(self, tid: str) -> bool:
        """Whether another process that is still running asked this."""
        try:
            pid = int(json.loads((self.root / "tasks" / f"{tid}.json").read_text(encoding="utf-8")).get("pid") or 0)
        except (OSError, ValueError):
            return False
        if pid in (0, os.getpid()):
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:  # running, but another user's
            return True
        return True

    def release_claims(self, *, owner: str | None = None) -> int:
        """Delete claim files for open tasks (all, or only those owned by ``owner``)."""
        removed = 0
        for tid in self.open_tasks():
            claim = self.root / "claims" / tid
            if not claim.exists():
                continue
            if owner is not None and _claim_info(claim)[1] != owner:
                continue
            claim.unlink(missing_ok=True)
            removed += 1
        return removed

    def _is_claimed(self, tid: str, now: float) -> bool:
        claim = self.root / "claims" / tid
        if not claim.exists():
            return False
        taken, _ = _claim_info(claim)
        return (now - taken) < RECLAIM_SECONDS

    def peek_next(self, *, now: float | None = None) -> Task | None:
        """Return the next open, unclaimed task without creating a claim file (ADR-119)."""
        now = time.time() if now is None else now
        for tid in self.open_tasks():
            if not self._is_claimed(tid, now):
                return self.load(tid)
        return None

    def claim_next(self, *, now: float | None = None, phase: str | None = None,
                   scene_id: str | None = None, owner: str | None = None) -> Task | None:
        with self._claiming():
            now = time.time() if now is None else now
            for tid in self.open_tasks():
                if phase is not None or scene_id is not None:
                    cand = self.load(tid)
                    if phase is not None:
                        from .agy_driver import phase_of

                        if phase_of(cand.stage) != phase:
                            continue
                    if scene_id is not None and cand.scene_id != scene_id:
                        continue
                if self._is_claimed(tid, now):
                    continue
                claim = self.root / "claims" / tid
                _write(claim, _claim_text(now, owner))  # whole at once: an empty one would read as nobody's
                if (self.root / "answers" / f"{tid}.json").exists():  # answered since the list was made
                    claim.unlink(missing_ok=True)
                    continue
                return self.load(tid)
        return None

    @contextmanager
    def _claiming(self) -> Iterator[None]:
        """One session at a time looks for a task and takes it (they are separate processes): looked at and taken in two
        steps, two of them got the same one."""
        with open(self.root / "claims.lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield  # closing the file lets go

    def check_draft(self, tid: str, text: str) -> dict[str, Any]:
        """Validate a draft answer (JSON, schema, unit_id alignment & programmatic QA) without recording it (ADR-119)."""
        from ..llm.schemas import output_model
        from ..qa.rules import check_translation

        schema_errors: list[str] = []
        alignment_errors: list[str] = []
        qa_findings: list[dict[str, Any]] = []
        if not (self.root / "tasks" / f"{tid}.json").exists():
            return {"ok": False, "schema_errors": [f"no task {tid}"], "alignment_errors": [], "qa_findings": []}
        task = self.load(tid)
        body = strip_fence(text)
        try:
            data = json.loads(body)
        except json.JSONDecodeError as exc:
            return {"ok": False, "schema_errors": [f"not valid JSON: {exc}"], "alignment_errors": [], "qa_findings": []}
        try:
            asked = json.loads(task.input)
        except (ValueError, TypeError):
            asked = None
        model = output_model(task.stage, asked)
        if model is not None:
            try:
                model.model_validate(data)
            except Exception as exc:
                schema_errors.append(str(exc)[:2000])
                return {"ok": False, "schema_errors": schema_errors, "alignment_errors": [], "qa_findings": []}

        if task.stage.split(":", 1)[0] == "translate" and isinstance(asked, dict) and isinstance(data, dict):
            units = [u for u in (asked.get("units") or []) if isinstance(u, dict) and "unit_id" in u]
            expected = {str(u["unit_id"]): str(u.get("source") or "") for u in units}
            raw_tr = data.get("translations")
            tr_list = raw_tr if isinstance(raw_tr, list) else []
            seen: dict[str, str] = {}
            for item in tr_list:
                if not isinstance(item, dict):
                    continue
                uid = str(item.get("unit_id") or "")
                if uid in seen:
                    alignment_errors.append(f"duplicate unit_id: {uid}")
                else:
                    seen[uid] = str(item.get("translated_text") or "")
            missing = sorted(set(expected) - set(seen))
            extra = sorted(set(seen) - set(expected))
            if missing:
                alignment_errors.append(f"missing unit_id(s): {', '.join(missing)}")
            if extra:
                alignment_errors.append(f"unexpected unit_id(s): {', '.join(extra)}")
            glossary = asked.get("glossary") or []
            for uid, src in expected.items():
                if uid not in seen:
                    continue
                findings = check_translation(
                    unit_id=uid,
                    kind="text",
                    source_text=src,
                    plain_text=src,
                    inline_map=_inline_map_from_source(src),
                    ruby_count=src.count("《"),
                    text=seen[uid],
                    glossary=glossary,
                )
                for f in findings:
                    qa_findings.append({"unit_id": f.unit_id, "type": f.type, "severity": f.severity,
                                        "evidence": f.evidence})

        # only what the engine refuses too: the rest (a word that may be offensive, a quote mark, a name) is a string's
        # look, which the engine has judged with context afterwards — refused here, a right answer had to be changed
        blocking = any(f["severity"] == "error" for f in qa_findings)
        return {
            "ok": not schema_errors and not alignment_errors and not blocking,
            "schema_errors": schema_errors,
            "alignment_errors": alignment_errors,
            "qa_findings": qa_findings,
        }

    def submit(self, tid: str, text: str, *, check_qa: bool = False) -> list[str]:
        """Check the answer against the stage's schema (and alignment/blocking QA when ``check_qa=True`` on
        ``translate`` tasks); write it only when it passes. Returns the problems found (empty: accepted)."""
        from ..llm.schemas import output_model

        if not (self.root / "tasks" / f"{tid}.json").exists():
            return [f"no task {tid}"]
        if (self.root / "answers" / f"{tid}.json").exists():
            return [f"{tid} is already answered"]
        task = self.load(tid)
        body = strip_fence(text)
        if check_qa and task.stage.split(":", 1)[0] == "translate":
            res = self.check_draft(tid, text)
            if not res["ok"]:
                problems = [*res["schema_errors"], *res["alignment_errors"]]
                problems.extend(
                    f"[{f['severity']}/{f['type']}] {f['unit_id']}: {f['evidence']}"
                    for f in res["qa_findings"] if f["severity"] == "error"
                )
                return problems or ["draft failed QA check"]
            _write(self.root / "answers" / f"{tid}.json", json.dumps({"text": body, "at": time.time()}, ensure_ascii=False))
            (self.root / "claims" / tid).unlink(missing_ok=True)
            return []
        try:
            data = json.loads(body)
        except json.JSONDecodeError as exc:
            return [f"not valid JSON: {exc}"]
        try:
            asked = json.loads(task.input)
        except json.JSONDecodeError:
            asked = None
        model = output_model(task.stage, asked)  # the request's own schema (a translation may ask for a list first)
        if model is not None:
            try:
                model.model_validate(data)
            except Exception as exc:  # pydantic.ValidationError: shown to the agent to correct
                return [str(exc)[:2000]]
        _write(self.root / "answers" / f"{tid}.json", json.dumps({"text": body, "at": time.time()}, ensure_ascii=False))
        (self.root / "claims" / tid).unlink(missing_ok=True)
        return []

    # ------------------------------------------------------------ run state
    def state(self) -> dict[str, Any]:
        p = self.root / "state.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}

    def set_state(self, **kw: Any) -> None:
        _write(self.root / "state.json", json.dumps({**self.state(), **kw}, ensure_ascii=False))

    def counts(self) -> dict[str, int]:
        tasks = len(list((self.root / "tasks").glob("*.json")))
        answered = len(list((self.root / "answers").glob("*.json")))
        return {"tasks": tasks, "answered": answered, "open": tasks - answered}
