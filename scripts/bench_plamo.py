"""Local, resumable PLaMo ablation on EPUB passages; existing databases are opened read-only.

Example: python scripts/bench_plamo.py book.epub --window 400:50 --window 800:50
  --compare gemini=/absolute/path/ncte.db --out workspace/exp/plamo-eiyu
Each window is START_ORDINAL:BODY_UNIT_COUNT. No LLM review or automatic rewrite is run.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import sqlite3
import time
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from ncte.epub.parser import load_epub, sha256_file
from ncte.epub.reassemble import extract_all_units
from ncte.epub.units import for_model
from ncte.library import book_id_for, unit_id_for
from ncte.llm.plamo import PlamoClient, native_source, pfml_prompt
from ncte.qa.rules import check_translation

ARMS = ("direct", "context", "history_glossary")


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def prepare(args):
    pkg = load_epub(args.epub)
    source_sha = sha256_file(args.epub)
    bid = book_id_for(source_sha)
    body = [(ordinal, u) for ordinal, (spine, u) in enumerate(extract_all_units(pkg))
            if spine is not None and u.translatable and u.kind in ("text", "heading") and not u.is_separator]
    comparisons = {}
    glossary = {}
    for entry in args.compare:
        label, path = entry.split("=", 1)
        db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        records = {}
        for row in db.execute("SELECT u.source_hash, t.text, t.model_id, t.run_id, t.id FROM translations t "
                              "JOIN units u ON u.id=t.unit_id WHERE u.book_id=? ORDER BY t.id", (bid,)):
            records[row["source_hash"]] = dict(row)
        comparisons[label] = records
        for row in db.execute("SELECT source_term,target_term FROM glossary WHERE book_id=?", (bid,)):
            glossary.setdefault(row["source_term"], row["target_term"])
        db.close()
    selected = []
    seen = set()
    for window in args.window:
        start, count = map(int, window.split(":"))
        indices = [i for i, (ordinal, _) in enumerate(body) if ordinal >= start][:count]
        for i in indices:
            ordinal, u = body[i]
            if ordinal in seen:
                continue
            seen.add(ordinal)
            before = [other.source_text for _, other in body[max(0, i - 2):i]
                      if other.resource_href == u.resource_href]
            after = [other.source_text for _, other in body[i + 1:i + 3]
                     if other.resource_href == u.resource_href]
            selected.append({"ordinal": ordinal, "window": window,
                             "unit_id": unit_id_for(bid, u.resource_href, u.xpath),
                             "source_hash": u.source_hash, "source": u.source_text,
                             "before": before, "after": after,
                             "glossary": [(s, t) for s, t in glossary.items() if s in u.plain_text],
                             "previous": {label: records.get(u.source_hash) for label, records in comparisons.items()}})
    selected.sort(key=lambda item: item["ordinal"])
    write_json(args.out / "manifest.json", {"epub": str(args.epub.resolve()), "epub_sha256": source_sha,
               "title": pkg.title, "arms": list(ARMS), "windows": args.window, "ruby": args.ruby, "units": selected,
               "method": "Raw PLaMo outputs; no retries for QA, no LLM review or rewriting. Context is two "
               "source units each side in the same resource; history is the arm's own last two outputs within "
               "the selected window. Glossary comes from the explicitly named prior databases. Prior texts are "
               "their latest saved translations and may have had reading/review; not an equal-prompt model ranking."})
    return selected, {ordinal: u for ordinal, u in body}


def report(args, selected, records):
    stats = {}
    for arm in ARMS:
        rows = [r for r in records.values() if r["arm"] == arm]
        stats[arm] = {"units": len(rows), "seconds": round(sum(r["seconds"] for r in rows), 2),
                      "completion_tokens": sum(r["usage"].get("completion_tokens", 0) for r in rows),
                      "truncated": sum(r["finish_reason"] == "length" for r in rows),
                      "qa_findings": dict(Counter(f["type"] for r in rows for f in r["qa"])),
                      "qa_error_units": sum(any(f["severity"] == "error" for f in r["qa"]) for r in rows)}
    write_json(args.out / "stats.json", stats)
    labels = list(selected[0]["previous"]) if selected else []
    def esc(s):
        return html.escape(str(s))
    cells = ["<!doctype html><meta charset=utf-8><title>PLaMo translation comparison</title>",
             "<style>body{font:16px/1.65 system-ui;margin:24px}table{border-collapse:collapse;width:100%}"
             "td,th{border:1px solid #bbb;padding:12px;vertical-align:top;min-width:220px;white-space:pre-wrap}"
             "th{background:#eee}small{color:#666}.scroll{overflow-x:auto}</style>",
             "<h1>PLaMo 原始譯文對照</h1><p>direct：獨立直翻；context：附近原文；history_glossary：附近原文＋本組近期譯文＋既有詞彙表。"
             "舊譯文可能經過讀書、校稿，不能當成相同流程的模型排名。QA 是程式旗標，未必是實際語義錯誤。</p>",
             "<pre>" + esc(json.dumps(stats, ensure_ascii=False, indent=2)) + "</pre>",
             "<div class=scroll><table><tr>" + "".join("<th>" + esc(x) + "</th>" for x in ["原文", *ARMS, *labels]) + "</tr>"]
    for item in selected:
        cells.append("<tr><td><small>§" + str(item["ordinal"]) + "</small><br>" + esc(item["source"]) + "</td>")
        for arm in ARMS:
            row = records.get((arm, item["unit_id"]))
            cells.append("<td>" + (esc(row["text"]) + "<br><small>" + esc(
                ", ".join(f["type"] for f in row["qa"])) + "</small>" if row else "尚未產生") + "</td>")
        for label in labels:
            prior = item["previous"][label]
            cells.append("<td>" + (esc(prior["text"]) if prior else "無同 source_hash 的舊譯文") + "</td>")
        cells.append("</tr>")
    cells.append("</table></div>")
    (args.out / "comparison.html").write_text("".join(cells), encoding="utf-8")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("epub", type=Path)
    p.add_argument("--window", action="append", required=True)
    p.add_argument("--compare", action="append", default=[])
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--base-url", default="http://127.0.0.1:18080")
    p.add_argument("--model", default="local/plamo-3-translate-8b")
    p.add_argument("--ruby", choices=["shown", "reference"], default="reference",
                   help="reference: intact base words, full ruby source retained in context; shown: legacy NCTE notation")
    p.add_argument("--prepare-only", action="store_true")
    args = p.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    selected, units = prepare(args)
    path = args.out / "outputs.jsonl"
    records = {}
    if path.exists():
        for line in path.read_text().splitlines():
            row = json.loads(line)
            records[row["arm"], row["unit_id"]] = row
    if args.prepare_only:
        report(args, selected, records)
        print(f"prepared {len(selected)} units at {args.out}", flush=True)
        return
    client = PlamoClient(args.base_url, max_attempts=2)
    for arm in ARMS:
        history = []
        last_window = None
        for index, item in enumerate(selected):
            if last_window != item["window"]:
                history = []
            last_window = item["window"]
            key = arm, item["unit_id"]
            context = ""
            if arm != "direct":
                context = "直前の原文：\n" + "\n".join(item["before"]) + "\n直後の原文：\n" + "\n".join(item["after"])
            gl = item["glossary"] if arm == "history_glossary" else []
            hist = history[-2:] if arm == "history_glossary" else []
            source = for_model(item["source"])
            context = for_model(context)
            if args.ruby == "reference":
                source, context = native_source(source, context)
            prompt = pfml_prompt(source, context=context, glossary=gl, history=hist)
            digest = hashlib.sha256(prompt.encode()).hexdigest()
            if key in records:
                row = records[key]
                if row["prompt_sha256"] != digest:
                    raise ValueError("Cannot resume: prompt changed; choose a new output directory")
            else:
                started = time.monotonic()
                response = client.translate_text(source, model=args.model, context=context, glossary=gl,
                                                 history=hist, max_tokens=2048, temperature=0)
                u = units[item["ordinal"]]
                qa = check_translation(unit_id=item["unit_id"], kind=u.kind, source_text=u.source_text,
                                       plain_text=u.plain_text, inline_map=u.inline_map, ruby_count=u.ruby_count,
                                       text=response.content)
                row = {"arm": arm, "unit_id": item["unit_id"], "ordinal": item["ordinal"],
                       "source_hash": item["source_hash"], "prompt_sha256": digest, "prompt": prompt,
                       "text": response.content, "usage": response.usage, "finish_reason": response.finish_reason,
                       "seconds": round(time.monotonic() - started, 3), "qa": [asdict(f) for f in qa]}
                with path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
                records[key] = row
            # A failed or truncated result is not trusted as translation history.
            if row["finish_reason"] == "stop" and not any(f["severity"] == "error" for f in row["qa"]):
                history.append((source, row["text"]))
            if (index + 1) % 10 == 0:
                report(args, selected, records)
                print(f"{arm}: {index + 1}/{len(selected)}", flush=True)
    report(args, selected, records)


if __name__ == "__main__":
    main()
