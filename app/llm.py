from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from typing import Any, Mapping
from urllib import error, parse, request

from phase2.normalization import ENTITY_ALIASES, NormalizationError, normalize_predicate

from phase2.ambiguity import AMBIGUITY_PROMPT
from phase2.extraction import EXTRACTION_PROMPT, split_coordinated_objects


class LLMConfigurationError(RuntimeError):
    """Raised when the configured LLM cannot be called."""


LLM_REQUEST_TIMEOUT = 120
GEMINI_FAST_MODEL = "gemini-3.5-flash-lite"
GEMINI_OVERLOAD_FALLBACK = "gemini-3.1-flash-lite"


class OpenAICompatibleClient:
    def __init__(self) -> None:
        self.base_url = os.getenv(
            "LLM_BASE_URL",
            "https://generativelanguage.googleapis.com",
        ).rstrip("/")
        self.api_key = os.getenv("LLM_API_KEY", "").strip()
        self.model = os.getenv("LLM_MODEL", GEMINI_FAST_MODEL)
        self.last_model_used = self.model

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    @staticmethod
    def _send(http_request: request.Request) -> Any:
        for attempt in range(3):
            try:
                with request.urlopen(http_request, timeout=LLM_REQUEST_TIMEOUT) as response:
                    return json.loads(response.read())
            except error.HTTPError as exc:
                response_body = exc.read().decode("utf-8", "replace")
                if exc.code in {429, 500, 502, 503, 504} and attempt < 2:
                    time.sleep(2**attempt)
                    continue
                try:
                    provider_error = json.loads(response_body)
                    detail = provider_error.get("error", {}).get("message", response_body)
                except (AttributeError, json.JSONDecodeError):
                    detail = response_body or str(exc.reason)
                raise LLMConfigurationError(
                    f"LLM provider returned HTTP {exc.code}: {detail}"
                ) from exc
            except (error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                raise LLMConfigurationError(f"LLM request failed: {exc}") from exc
        raise LLMConfigurationError("LLM provider remained unavailable after retries")

    def _complete_with_model(self, system: str, user: str, model: str) -> Any:
        if parse.urlsplit(self.base_url).hostname == "generativelanguage.googleapis.com":
            model_id = model.removeprefix("models/")
            thinking_level = "MINIMAL" if model_id == GEMINI_FAST_MODEL else "LOW"
            endpoint = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"{parse.quote(model_id, safe='')}:generateContent"
            )
            payload = json.dumps({
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
                "generationConfig": {
                    "temperature": 0,
                    "responseMimeType": "application/json",
                    "thinkingConfig": {"thinkingLevel": thinking_level},
                    "maxOutputTokens": 2048,
                },
            }).encode()
            http_request = request.Request(
                endpoint,
                data=payload,
                headers={
                    "x-goog-api-key": self.api_key,
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            body = self._send(http_request)
            try:
                parts = body["candidates"][0]["content"]["parts"]
                content = "".join(
                    part["text"] for part in parts
                    if isinstance(part.get("text"), str) and not part.get("thought", False)
                )
                return json.loads(content)
            except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
                raise LLMConfigurationError(
                    "Gemini response did not contain valid JSON content"
                ) from exc

        payload = json.dumps({
            "model": model,
            "temperature": 0,
            "reasoning_effort": "low",
            "max_tokens": 2048,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": {"type": "json_object"},
        }).encode()
        base_url = self.base_url
        endpoint = (
            base_url
            if base_url.endswith("/chat/completions")
            else f"{base_url}/chat/completions"
        )
        http_request = request.Request(
            endpoint,
            data=payload,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            body = self._send(http_request)
            return json.loads(body["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            raise LLMConfigurationError("LLM response did not contain valid JSON content") from exc

    def _complete(self, system: str, user: str) -> Any:
        if not self.enabled:
            raise LLMConfigurationError("LLM_API_KEY is not configured")

        self.last_model_used = self.model
        is_gemini = (
            parse.urlsplit(self.base_url).hostname == "generativelanguage.googleapis.com"
        )
        try:
            return self._complete_with_model(system, user, self.model)
        except LLMConfigurationError as primary_error:
            primary_message = str(primary_error).lower()
            can_fallback = (
                is_gemini
                and self.model != GEMINI_OVERLOAD_FALLBACK
                and (
                    "http 503" in primary_message
                    or "timed out" in primary_message
                )
            )
            if not can_fallback:
                raise

            try:
                result = self._complete_with_model(
                    system,
                    user,
                    GEMINI_OVERLOAD_FALLBACK,
                )
            except LLMConfigurationError as fallback_error:
                raise LLMConfigurationError(
                    f"Gemini model {self.model} was unavailable and fallback "
                    f"{GEMINI_OVERLOAD_FALLBACK} failed: {fallback_error}"
                ) from fallback_error

            self.last_model_used = GEMINI_OVERLOAD_FALLBACK
            return result

    def extract(self, conversation: str, predicates: list[str], subject: str) -> Any:
        system = EXTRACTION_PROMPT.format(predicates=", ".join(predicates))
        return self._complete(system, f"The speaker is {subject}.\n{conversation}")

    def resolve_ambiguity(self, context: Mapping[str, Any]) -> Any:
        return self._complete(AMBIGUITY_PROMPT, json.dumps(dict(context), default=str))

    def expand_query_variants(self, question: str) -> list[str]:
        system = (
            "Generate equivalent ways to ask the same factual question. "
            "Return JSON exactly like "
            '{"variants":["string"]}. '
            "Include short-form and expanded-place-name variants when useful. "
            "Do not add, remove, or change the subject or predicate."
        )
        result = self._complete(system, question)
        variants = result.get("variants") if isinstance(result, Mapping) else None
        if not isinstance(variants, list):
            return []
        return [str(value).strip() for value in variants if isinstance(value, str) and value.strip()]

    def resolve_query_predicate(self, question: str, predicates: list[str]) -> str | None:
        candidates = sorted(set(predicates))
        if not candidates:
            return None
        system = (
            "Identify which existing stored predicate the question asks about. "
            "Return JSON exactly as {\"predicate\":\"exact_name\"} or "
            "{\"predicate\":null} if none match. Choose only an exact name from "
            "the available predicates. Match by meaning and verb tense; never "
            "invent or rename a predicate."
        )
        result = self._complete(
            system,
            json.dumps({
                "question": question,
                "available_predicates": candidates,
            }),
        )
        if not isinstance(result, Mapping):
            raise LLMConfigurationError("query predicate response must be a JSON object")
        predicate = result.get("predicate")
        if predicate is None:
            return None
        if not isinstance(predicate, str):
            raise LLMConfigurationError("query predicate must be a string or null")
        try:
            return normalize_predicate(predicate, set(candidates))
        except NormalizationError as exc:
            raise LLMConfigurationError(
                "query model selected a predicate that is not registered"
            ) from exc


def demo_extract(conversation: str, subject: str, reference_time: datetime) -> dict[str, list[dict[str, Any]]]:
    """Small deterministic fallback so the UI is usable without an LLM key."""
    facts: list[dict[str, Any]] = []
    negated_patterns = [
        (
            r"\b(?:and\s+)?not\s+in\s+([A-Za-z0-9][A-Za-z0-9 .&'-]*?)"
            r"(?=[.,]|$)",
            "invests_in",
        ),
        (
            r"\b(?:do(?:es)?\s+not|don[' ]t|doesn[' ]t|never|no\s+longer)\s+"
            r"(?:like|likes)\s+([A-Za-z][A-Za-z .'-]*?)"
            r"(?=[.,]|$)",
            "likes",
        ),
        (
            r"\b(?:do(?:es)?\s+not|don[' ]t|doesn[' ]t)\s+(?:live|lives)\s+(?:in|at)\s+"
            r"([A-Za-z][A-Za-z .'-]*?)"
            r"(?=[.,]|$)",
            "lives_in",
        ),
    ]
    for pattern, predicate in negated_patterns:
        for match in re.finditer(pattern, conversation, re.IGNORECASE):
            object_value = match.group(1).strip(" ,.")
            if object_value:
                facts.append({
                    "subject": subject,
                    "predicate": predicate,
                    "object": ENTITY_ALIASES.get(object_value.lower(), object_value),
                    "confidence": 0.85,
                    "time_expression": "",
                    "negated": True,
                })
    patterns = [
        (
            r"\binvest(?:ing|ed|s)?\s+in\s+"
            r"([A-Za-z0-9][A-Za-z0-9 .&'-]*?)"
            r"(?=(?:,\s*)?(?:and\s+)?not\s+in\b|[.,]|$)",
            "invests_in",
        ),
        (
            r"\b(?:work(?:s|ing)?|joined)\b(?:\s+(?:at|for|with))?\s+"
            r"([A-Za-z0-9][A-Za-z0-9 .&'-]*?)"
            r"(?=(?:\s+(?:last|this|previous|next|since)\b)|[.,]|$)",
            "works_at",
        ),
        (
            r"\b(?:live|lives|living|based|reside(?:s|d)?|stay(?:s|ed)?|based)\b"
            r"(?:\s+in|\s+at)?\s+([A-Za-z][A-Za-z .'-]*?)"
            r"(?=[.,]|$)",
            "lives_in",
        ),
        (
            r"\b(?:my\s+)?(?:favorite|favourite)\s+food\s+(?:is|was)\s+"
            r"([A-Za-z][A-Za-z .'-]*?)"
            r"(?=[.,]|$)",
            "favourite_food",
        ),
        (
            r"\b(?:i\s+)?like(?:s)?\s+([A-Za-z][A-Za-z .'-]*?)"
            r"(?=[.,]|$)",
            "likes",
        ),
        (
            r"\b(?:role\s+(?:is|was)|as\s+a|am\s+a)\s+"
            r"([A-Za-z][A-Za-z .'-]*?)"
            r"(?=[.,]|$)",
            "has_role",
        ),
    ]
    for pattern, predicate in patterns:
        for match in re.finditer(pattern, conversation, re.IGNORECASE):
            object_value = match.group(1).strip(" ,.")
            if not object_value:
                continue
            time_expression = ""
            if predicate == "works_at":
                since_match = re.search(
                    r"\bsince\s+(?P<expression>(?:\d{1,2}\s+)?[A-Za-z]+\s+\d{4}|"
                    r"[A-Za-z]+\s+\d{4}|\d{4}-\d{2}-\d{2}|\d{4})",
                    conversation,
                    re.IGNORECASE,
                )
                if since_match:
                    time_expression = "since " + since_match.group("expression")
                else:
                    relative_match = re.search(
                        r"\b(last\s+(?:week|month|year)|yesterday|today)\b",
                        object_value,
                    )
                    if relative_match:
                        time_expression = relative_match.group(1)
                    elif re.search(r"\blast\s+(?:week|month|year)\b", conversation, re.IGNORECASE):
                        time_expression = re.search(
                            r"\b(last\s+(?:week|month|year))\b",
                            conversation,
                            re.IGNORECASE,
                        ).group(1)
            facts.append({
                "subject": subject,
                "predicate": predicate,
                "object": ENTITY_ALIASES.get(object_value.lower(), object_value),
                "confidence": 0.75,
                "time_expression": time_expression,
            })
    negated_values = {
        fact["object"].lower()
        for fact in facts
        if fact.get("negated")
    }
    if negated_values:
        facts = [
            fact for fact in facts
            if not (
                fact.get("predicate") == "likes"
                and fact["object"].lower() in negated_values
                and not fact.get("negated")
            )
        ]
    split_facts: list[dict[str, Any]] = []
    seen: set[tuple[str, str, bool]] = set()
    for fact in facts:
        for object_value, negated in split_coordinated_objects(
            fact["predicate"], fact["object"], bool(fact.get("negated", False))
        ):
            key = (fact["predicate"], object_value.casefold(), negated)
            if key in seen:
                continue
            seen.add(key)
            split_facts.append({
                **fact,
                "object": object_value,
                "negated": negated,
            })
    return {"facts": split_facts}
