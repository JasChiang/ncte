---
name: ncte-translate
description: Translate a Japanese EPUB (light novel, novel) into Taiwan Traditional Chinese with the NCTE engine on Antigravity (agy + MCP), Claude Code, or Codex — no API key required. Use when the user asks to translate a Japanese EPUB, build series memory (read-only), align an official Chinese edition, or continue a translation.
---

# ncte-translate

NCTE does the bookkeeping a careful translator does — reads the whole book first (scenes, who speaks to whom,
genders, relations, names), fixes renderings, translates scene by scene with that memory, then proofreads against
the source and checks every fix. Install it once from its checkout: `pip install -e '.[agent]'`.

## Antigravity (`agy`) via MCP + Skill (policy-compliant, no raw-model proxy)

Register NCTE as an MCP server in Antigravity once (point to the venv's `ncte` binary):

```bash
agy mcp add ncte /path/to/ncte/.venv/bin/ncte mcp
```

Then run `agy` interactively or in headless mode (`agy -p`) and let Antigravity drive the MCP tools directly:

```bash
agy --model gemini-4-hydrogen-medium -p \
  "Use the ncte MCP tools to translate BOOK.epub into workspace/my-book and export OUT.epub."
```

Available MCP tools (`ncte mcp`):
- `ncte_start(epub_path, workspace, limit_units=None, read_only=False)` — import the EPUB and start the background engine (`read_only=True` stops after reading + naming to build series memory).
- `ncte_next_task(workspace, wait_seconds=5.0, compact=False, phase=None, scene_id=None, worker=None)` — claim the next task. With `compact=True`, returns file paths (`rules_file`, `input_file`, `schema_file`) to read via native `read_file` without repeating shared rules. With `phase`/`scene_id`, returns `phase_done: True` (without claiming) when no matching task is open and another phase/scene is waiting.
- `ncte_check_draft(workspace, task_id, output)` — optional dry-run check for a draft JSON answer (schema, `unit_id` alignment, placeholders & programmatic QA).
- `ncte_submit(workspace, task_id, output, check_qa=True)` — submit ONE JSON object as text; for `translate` tasks it automatically validates schema, `unit_id` alignment, and blocking programmatic QA in one step, so you do not need to call `ncte_check_draft` first. If `accepted` is false, fix the listed `problems` and resubmit.
- `ncte_status(workspace)` — check run status and open tasks.
- `ncte_export(workspace, output_path)` — rebuild and validate the translated EPUB.
- `ncte_stop(workspace)` / `ncte_resume(workspace)` — pause or resume a run.
- `ncte_official_import(workspace, zh_epub_path)` / `ncte_official_status(workspace)` — align an official Chinese EPUB for the volume and capture character voice examples.

## CLI task loop (`ncte agent`, works with any agent without MCP)

| step | command |
|---|---|
| start | `ncte agent start BOOK.epub -w WORKSPACE [--limit-units N] [--read-only]` |
| next task | `ncte agent next -w WORKSPACE` → prints `task_id`, `stage`, `effort`, and a `file` with the instructions, input and schema |
| answer | write ONE JSON object to a file, then `ncte agent submit -w WORKSPACE TASK_ID answer.json` |
| progress | `ncte agent status -w WORKSPACE` |
| finish | `ncte agent export OUT.epub -w WORKSPACE` |
| pause / continue | `ncte agent stop -w WORKSPACE` / `ncte agent resume -w WORKSPACE` |

## Answering a task (MCP or CLI)

1. `ncte_start` once (one workspace per book).
2. Repeat until `ncte_next_task` returns `task_id: null` **and** `run_status` is `completed` (or another final status):
   - Call `ncte_next_task` (if `engine_alive` is true and `task_id` is null, call `ncte_next_task` again).
   - Read the task's `instructions` (system prompt), `input` (JSON), and `output_schema` in full.
   - Produce **ONE valid JSON object** matching `output_schema` and `instructions` — no prose, no markdown code fence.
   - Call `ncte_submit`; if `accepted` is false, fix every item in `problems` and call `ncte_submit` again.
3. Call `ncte_export` once `run_status` is `completed` (unless `read_only=True`).

Guidelines:
- Each task is independent. Judge only from its `instructions` and `input` — the engine gives you the visibility-filtered context (earlier paragraphs, characters, genders, glossary, official examples, who speaks to whom). Never leak spoilers from later in the book.
- Ids in the input are short codes (`P1`, `C2`, …): answer with the same codes. Optional fields may be left out.

## Claude Code direct provider (alternative)

```bash
NCTE_LLM_PROVIDER=claude ncte translate BOOK.epub --mode context   # or: ncte gui → 設定 → Claude 方案
ncte export BOOK.epub
```
