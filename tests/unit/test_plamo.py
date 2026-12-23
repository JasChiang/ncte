"""Native text translation, alignment, provenance, and failures at the PLaMo boundary."""

import json

import httpx
import pytest

from ncte.cli import make_client
from ncte.config import Config
from ncte.errors import EmptyAnswerError, ModelOutputError, RequestRejectedError
from ncte.llm.base import LLMRequest
from ncte.llm.plamo import STOP, PlamoClient, native_source, pfml_prompt
from ncte.llm.schemas import TranslationBatchOutput


def client(answers):
    seen = []

    def server(req):
        if req.url.path == "/api/v0/models":
            return httpx.Response(404)
        if req.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "plamo"}]})
        assert req.url.path == "/v1/completions"
        seen.append(json.loads(req.content))
        answer = answers.pop(0)
        if isinstance(answer, str):
            answer = {"choices": [{"text": answer, "finish_reason": "stop"}],
                      "usage": {"prompt_tokens": 10, "completion_tokens": 3}}
        return httpx.Response(200, json=answer)

    return PlamoClient(transport=httpx.MockTransport(server)), seen


def request(**kwargs):
    payload = {"task": "translate", "target_language": "zh-TW",
               "units": [{"unit_id": "P1", "source": "⟦1⟧花。⟦/1⟧"}, {"unit_id": "P2", "source": "雪。"}],
               "glossary": [{"ja": "花", "zh": "花朵"},
                            {"ja": "母", "zh": "母親", "may_refer_to": [{"ja": "A"}, {"ja": "B"}]}]}
    return LLMRequest(stage="translate", model="local/default", schema_name="ncte_translate",
                      messages=[{"role": "system", "content": "JSON RULES"},
                                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}], **kwargs)


def test_native_prompt_uses_official_order_and_language():
    p = pfml_prompt("雪。", context="冬。", history=[("花。", "花朵。")], glossary=[("雪", "白雪")])
    assert p.startswith("<|plamo:tag|>dataset<|plamo:msg|>translation<|plamo:tag|>context")
    assert p.index("冬。") < p.index("花。") < p.index("花朵。") < p.index("glossary") < p.index("雪。")
    assert p.endswith("<|plamo:tag|>output<|plamo:key|>lang<|plamo:val|>zh-hant<|plamo:msg|>")


def test_ruby_words_are_intact_and_original_readings_are_still_visible():
    original = "⟦1⟧骨\ufff9董\ufffaとう\ufffb品と強敵《とも》と《夜明けの旅団》。⟦/1⟧"
    source, context = native_source(original, "前の段落")
    assert source == "⟦1⟧骨董品と強敵と《夜明けの旅団》。⟦/1⟧"
    assert "董《とう》" in context and "強敵《とも》" in context
    assert context.startswith("前の段落\n")


def test_native_batch_keeps_ids_markers_history_glossary_and_actual_prompts():
    c, seen = client(["⟦1⟧花朵。⟦/1⟧", "雪。"])
    response = c.complete(request())
    out = TranslationBatchOutput.model_validate_json(response.content)
    assert [(t.unit_id, t.translated_text) for t in out.translations] == [
        ("P1", "⟦1⟧花朵。⟦/1⟧"), ("P2", "雪。")]
    assert len(seen) == 2
    assert "JSON RULES" not in seen[0]["prompt"]
    assert "<|plamo:index|>花<|plamo:item|>花朵" in seen[0]["prompt"]
    assert "<|plamo:index|>母" not in seen[0]["prompt"]
    assert "<|plamo:msg|>⟦1⟧花朵。⟦/1⟧<|plamo:tag|>glossary" in seen[1]["prompt"]
    assert all("response_format" not in p and "messages" not in p and p["stop"] == STOP for p in seen)
    assert response.usage["prompt_tokens"] == 20 and response.cost_usd == 0
    assert response.usage["plamo_calls"][0]["prompt"] == seen[0]["prompt"]
    assert response.structured_mode == "prompt_only"


def test_truncated_batch_stops_and_propagates_length():
    c, seen = client([{"choices": [{"text": "花", "finish_reason": "length"}]}])
    response = c.complete(request())
    assert response.finish_reason == "length" and len(seen) == 1


@pytest.mark.parametrize("answer,error", [
    ({"choices": []}, ModelOutputError),
    ({"choices": [{"text": 42, "finish_reason": "stop"}]}, ModelOutputError),
    ({"choices": [{"text": "", "finish_reason": "stop"}]}, EmptyAnswerError),
    ({"choices": [{"text": "花", "finish_reason": "unknown"}]}, ModelOutputError),
])
def test_bad_completions_are_not_accepted(answer, error):
    c, _ = client([answer])
    with pytest.raises(error):
        c.translate_text("花。")


def test_analysis_is_not_fabricated_and_reserved_tokens_are_rejected():
    c, seen = client([])
    req = request()
    req.stage = "scene_analyze"
    with pytest.raises(RequestRejectedError, match="translation only"):
        c.complete(req)
    with pytest.raises(RequestRejectedError, match="reserved"):
        c.translate_text("<|plamo:tag|>")
    assert not seen


def test_config_selects_opt_in_adapter():
    cfg = Config()
    cfg.openrouter.provider = "local"
    cfg.openrouter.local_translation_format = "plamo"
    assert isinstance(make_client(cfg), PlamoClient)
