"""Native plain-text completions pass through the existing EPUB translation and export checks."""

import json

import httpx

from ncte.exporter import export_book
from ncte.llm.fake import FakeLLM, fake_translate_text
from ncte.llm.plamo import PlamoClient

from ..helpers import run_book


def test_native_text_epub_pipeline_and_export(conn, cfg, fixtures):
    sent = []

    def server(req):
        if req.url.path == "/api/v0/models":
            return httpx.Response(404)
        if req.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "plamo-test"}]})
        payload = json.loads(req.content)
        sent.append(payload)
        source = payload["prompt"].rsplit("<|plamo:tag|>input", 1)[1].split("<|plamo:msg|>", 1)[1]
        source = source.split("<|plamo:tag|>output", 1)[0]
        return httpx.Response(200, json={"choices": [{"text": fake_translate_text(source, []),
                                                      "finish_reason": "stop"}],
                                        "usage": {"prompt_tokens": 20, "completion_tokens": 10}})

    cfg.openrouter.provider = "local"
    cfg.openrouter.model = "local/plamo-test"
    cfg.openrouter.local_translation_format = "plamo"
    cfg.review.automatic_review = "off"
    # An earlier chat run with this same server model id must not make native-format units look cached.
    cfg.openrouter.local_translation_format = "chat"
    run_book(conn, cfg, fixtures["ruby"], FakeLLM(models=[cfg.openrouter.model]))
    cfg.openrouter.local_translation_format = "plamo"
    cfg.openrouter.stage_reasoning = {}  # FakeLLM advertised reasoning; this native model does not.
    client = PlamoClient(transport=httpx.MockTransport(server))
    book, rid, summary = run_book(conn, cfg, fixtures["ruby"], client)
    assert summary.status == "completed", summary
    exported = export_book(conn, cfg, book, run_epubcheck=False)
    assert exported.validation.ok
    assert exported.stats["untranslated_kept_original"] == 0
    rows = conn.execute("SELECT usage_json, structured_mode FROM llm_requests WHERE run_id=?", (rid,)).fetchall()
    assert rows and sent
    assert all(json.loads(r["usage_json"])["native_format"] == "pfml3-v2" for r in rows)
    assert all(r["structured_mode"] == "prompt_only" for r in rows)
    assert conn.execute("SELECT prompt_version FROM translations WHERE run_id=? LIMIT 1", (rid,)).fetchone()[0].startswith("translate-plamo/v2#")
