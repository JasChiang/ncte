"""Experimental PLaMo 3 Translate adapter: native PFML3, one source unit per completion.

The model returns text, not NCTE's JSON. The adapter assigns the known unit id and validates the
envelope; the translator still checks placeholders, alignment and QA. No analysis is fabricated.
Official format: https://huggingface.co/pfnet/plamo-3-translate-8b#pfml3-prompt-format
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..epub.units import RUBY_NOTATION, for_model
from ..errors import EmptyAnswerError, ModelOutputError, RequestRejectedError
from .base import LLMRequest, LLMResponse
from .local import LocalClient
from .schemas import TranslationBatchOutput, UnitTranslation

STOP = ["<|plamo:tag|>", "<|plamo:bos|>"]
FORMAT_VERSION = 2  # also separates the native translation cache from ordinary chat prompts


def native_source(source: str, context: str = "") -> tuple[str, str]:
    """Keep the base word intact in the input; preserve the complete ruby text as reference.

    Splitting a word with NCTE's custom reading notation hurts this model (real-book ablation).
    Readings may be meaningful wordplay, so they are moved to context, never silently discarded.
    Layout placeholders and the author's non-reading brackets remain in the input.
    """
    shown = for_model(source)
    base = RUBY_NOTATION.sub("", shown)
    if base != shown:
        context = context + ("\n" if context else "") + "ルビ付きの原文（参考）：\n" + shown
    return base, context


class _Choice(BaseModel):
    text: str = Field(strict=True)
    finish_reason: Literal["stop", "length"]


class _Completion(BaseModel):
    choices: list[_Choice] = Field(min_length=1, max_length=1)


class _Unit(BaseModel):
    unit_id: str
    source: str


class _Input(BaseModel):
    model_config = ConfigDict(extra="allow")
    task: Literal["translate"]
    target_language: Literal["zh-TW", "zh-hant"]
    units: list[_Unit] = Field(min_length=1)


def pfml_prompt(source: str, *, context: str = "", glossary: Sequence[tuple[str, str]] = (),
                history: Sequence[tuple[str, str]] = ()) -> str:
    """Native Japanese → Traditional Chinese. The official MLX server adds BOS automatically."""
    texts = [source, context, *(s for pair in glossary for s in pair), *(s for pair in history for s in pair)]
    if any("<|plamo:" in s for s in texts):
        raise RequestRejectedError("source/context contains reserved PFML3 tokens")
    if not source.strip():
        raise RequestRejectedError("PLaMo needs nonempty source text")
    prompt = "<|plamo:tag|>dataset<|plamo:msg|>translation"
    if context:
        prompt += "<|plamo:tag|>context<|plamo:msg|>" + context
    inp = "<|plamo:tag|>input<|plamo:key|>lang<|plamo:val|>ja<|plamo:msg|>"
    out = "<|plamo:tag|>output<|plamo:key|>lang<|plamo:val|>zh-hant<|plamo:msg|>"
    for ja, zh in history:
        prompt += inp + ja + out + zh
    if glossary:
        prompt += "<|plamo:tag|>glossary"
        for ja, zh in glossary:
            prompt += "<|plamo:index|>" + ja + "<|plamo:item|>" + zh
    return prompt + inp + source + out


class PlamoClient(LocalClient):
    """Opt-in local translation format. Reading/review must use a separately selected model."""

    def list_models(self) -> list[dict[str, Any]]:
        models = super().list_models()
        for model in models:
            model["supported_parameters"] = ["temperature", "max_tokens"]
        return models

    def build_payload(self, req: LLMRequest) -> dict[str, Any]:
        # Called only by translate_text, after conversion to PFML3. Never send grammar or system messages.
        return {"model": self.server_id(req.model), "prompt": req.messages[-1]["content"], "stream": False,
                "temperature": 0 if req.temperature is None else req.temperature,
                "max_tokens": req.max_tokens or 2048, "stop": STOP}

    def _parse(self, body: dict[str, Any], req: LLMRequest, latency: int, attempt: int) -> LLMResponse:
        try:
            checked = _Completion.model_validate(body)
        except ValidationError as exc:
            raise ModelOutputError(f"invalid PLaMo completion: {exc}") from exc
        response = super()._parse(body, req, latency, attempt)
        # Some runtimes leave the stop token in the returned text.
        text = checked.choices[0].text
        for stop in STOP:
            if text.endswith(stop):
                text = text[:-len(stop)]
        response.content = text
        if not text.strip() and response.finish_reason != "length":
            raise EmptyAnswerError("PLaMo returned no translation", usage=response.usage, latency_ms=latency)
        return response

    def translate_text(self, source: str, *, model: str = "local/default", context: str = "",
                       glossary: Sequence[tuple[str, str]] = (), history: Sequence[tuple[str, str]] = (),
                       max_tokens: int = 2048, temperature: float = 0) -> LLMResponse:
        prompt = pfml_prompt(source, context=context, glossary=glossary, history=history)
        req = LLMRequest(stage="translate", model=model, schema_name="plamo_text",
                         messages=[{"role": "user", "content": prompt}], structured_mode="prompt_only",
                         max_tokens=max_tokens, temperature=temperature)
        return super().complete(req)

    def complete(self, req: LLMRequest) -> LLMResponse:
        if req.stage != "translate":
            raise RequestRejectedError("PLaMo native format supports translation only; select a stage model for "
                                       f"{req.stage} (or disable that step)")
        try:
            payload = json.loads(req.messages[-1]["content"])
            data = _Input.model_validate(payload)
        except (ValueError, IndexError) as exc:
            raise RequestRejectedError(f"invalid PLaMo translation input: {exc}") from exc
        if payload.get("read_through"):
            raise RequestRejectedError("PLaMo native format cannot supply read_through analysis; set it to false")
        glossary = [(g["ja"], g["zh"]) for g in payload.get("glossary", [])
                    if g.get("ja") and g.get("zh") and not g.get("may_refer_to")]
        # Keep ambiguous term senses in the reference context, not as forced glossary replacements.
        context = {k: v for k, v in payload.items() if k not in ("task", "target_language", "units")}
        history = [(p["source"], p["translation"]) for p in payload.get("context_before", [])
                   if p.get("source") and p.get("translation")][-2:]
        result: list[UnitTranslation] = []
        usage: dict[str, Any] = {"native_format": f"pfml3-v{FORMAT_VERSION}", "plamo_calls": []}
        latency = attempts = 0
        finish = "stop"
        for unit in data.units:
            reference = {**context, "batch_source": [u.model_dump() for u in data.units]}
            source, reference_text = native_source(unit.source, json.dumps(reference, ensure_ascii=False))
            native_history = [(native_source(ja)[0], zh) for ja, zh in history]
            response = self.translate_text(source, model=req.model,
                                           context=reference_text,
                                           glossary=glossary, history=native_history,
                                           max_tokens=req.max_tokens or 2048,
                                           temperature=0 if req.temperature is None else req.temperature)
            usage["plamo_calls"].append({"prompt": pfml_prompt(
                source, context=reference_text, glossary=glossary, history=native_history),
                "text": response.content, "finish_reason": response.finish_reason, "usage": response.usage})
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                if isinstance(value := response.usage.get(key), (int, float)):
                    usage[key] = usage.get(key, 0) + value
            latency += response.latency_ms
            attempts += response.attempts
            result.append(UnitTranslation(unit_id=unit.unit_id, translated_text=response.content))
            if response.finish_reason == "length":
                finish = "length"
                break  # upstream records truncation and retries; never accept a partial batch
            history = [*history, (unit.source, response.content)][-2:]
        output = TranslationBatchOutput(translations=result)
        return LLMResponse(content=output.model_dump_json(), model=req.model, provider="local", cost_usd=0,
                           usage=usage, latency_ms=latency, attempts=attempts, finish_reason=finish,
                           structured_mode="prompt_only")
