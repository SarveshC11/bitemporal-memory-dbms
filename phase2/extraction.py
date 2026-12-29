from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping, Optional

from .models import ExtractedFact
from .ambiguity import AmbiguityDecision, parse_ambiguity_decision
from .normalization import EntityResolver, normalize_predicate
from .time_resolution import resolve_time_expression

EXTRACTION_PROMPT = """Extract only facts explicitly stated in the conversation.
Return JSON matching this shape exactly:
{{"facts":[{{"subject":"string","predicate":"string","object":"string",
"confidence":0.0,"time_expression":"string","negated":false,
"single_valued":false}}]}}
Prefer these predicates when they accurately describe a fact: {predicates}.
Use the exact predicate spelling from this list; do not substitute a verb tense
or paraphrase. Reuse an existing predicate for semantically equivalent facts.
For any other explicit fact, create a concise, specific snake_case predicate
(for example salary, date_of_birth, weight_kg, owns, or has_child); do not omit
a fact just because its predicate is not listed. Preserve the stated value,
including amounts and units, in object.
Set single_valued to true when only one value can apply at a time (such as
salary or date_of_birth); use false for values that can naturally have several
at once (such as likes, skills, or languages).
Use invests_in for a person's investment in a company or asset, including
negative statements about investments; do not map investments to works_at.
For short forms and alternate names, return the canonical entity name
(for example, BLR or Bangalore as Bengaluru).
Set negated to true for statements that explicitly say not, never, no longer,
or do not/does not. Put the positive value in object (for example, "burger").
When one statement coordinates multiple objects with "and", "or", or commas,
return one fact per object and apply negation to the matching object only.
Do not treat investing in, buying, or owning a company as working for it.
If a statement does not match an allowed predicate, omit it rather than
reclassifying it as a different relationship.
Use the conversation timestamp as the reference for relative time expressions.
Do not infer unstated facts. Use an empty time_expression when the fact starts at
the conversation timestamp."""

_NEGATED_OBJECT_PREFIX = re.compile(
    r"^(?:not(?!\s+only\b)(?:\s+in)?|never|no\s+longer|does\s+not|do\s+not|"
    r"doesn't|don't)\s+",
    re.IGNORECASE,
)


def split_coordinated_objects(
    predicate: str,
    object_value: str,
    negated: bool = False,
) -> list[tuple[str, bool]]:
    """Split coordinated preference objects and retain negation per item."""
    if predicate not in {"likes", "invests_in"}:
        return [(object_value.strip(), negated)]

    objects = re.split(r"\s+(?:and|or)\s+|,\s*", object_value, flags=re.IGNORECASE)
    split: list[tuple[str, bool]] = []
    for value in objects:
        value = value.strip(" ,.")
        if not value:
            continue
        prefix = _NEGATED_OBJECT_PREFIX.match(value)
        item_negated = negated or prefix is not None
        if prefix is not None:
            value = value[prefix.end():].strip(" ,.")
        if value:
            split.append((value, item_negated))
    return split


class ExtractionError(ValueError):
    """Raised when structured extraction output is invalid."""


def _payload(value: Any) -> Mapping[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ExtractionError("extractor did not return valid JSON") from exc
    if not isinstance(value, Mapping) or not isinstance(value.get("facts"), list):
        raise ExtractionError("extractor output must be an object with a facts array")
    return value


class ExtractionPipeline:
    def __init__(
        self,
        allowed_predicates: Iterable[str],
        extractor: Callable[[str], Any],
        entity_resolver: Optional[EntityResolver] = None,
        ambiguity_resolver: Optional[Callable[[Mapping[str, Any]], Any]] = None,
        allow_new_predicates: bool = False,
    ) -> None:
        self._allowed = set(allowed_predicates)
        self._extractor = extractor
        self._entities = entity_resolver or EntityResolver()
        self._ambiguity_resolver = ambiguity_resolver
        self._allow_new_predicates = allow_new_predicates

    def extract(self, conversation: str, reference_time: datetime) -> list[ExtractedFact]:
        data = _payload(self._extractor(conversation))
        facts: list[ExtractedFact] = []
        seen_facts: set[tuple[str, str, str, datetime, Optional[datetime], bool]] = set()
        for index, raw in enumerate(data["facts"]):
            if not isinstance(raw, Mapping):
                raise ExtractionError(f"fact {index} must be an object")
            required = {"subject", "predicate", "object", "confidence", "time_expression"}
            missing = required - raw.keys()
            if missing:
                raise ExtractionError(f"fact {index} missing fields: {sorted(missing)}")
            confidence = raw["confidence"]
            if not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
                raise ExtractionError(f"fact {index} confidence must be between 0 and 1")
            single_valued = raw.get("single_valued", False)
            if not isinstance(single_valued, bool):
                raise ExtractionError(f"fact {index} single_valued must be a boolean")
            try:
                predicate = normalize_predicate(
                    str(raw["predicate"]),
                    self._allowed,
                    allow_new=self._allow_new_predicates,
                )
            except ValueError:
                if self._ambiguity_resolver is None:
                    raise
                decision = parse_ambiguity_decision(self._ambiguity_resolver({
                    "conversation": conversation,
                    "fact": dict(raw),
                    "allowed_predicates": sorted(self._allowed),
                }))
                if decision.decision == "reject":
                    continue
                if not decision.predicate:
                    raise ValueError("ambiguity resolver must provide a predicate")
                predicate = normalize_predicate(
                    decision.predicate,
                    self._allowed,
                    allow_new=self._allow_new_predicates,
                )
            resolved_time = resolve_time_expression(str(raw["time_expression"]), reference_time)
            negated = bool(raw.get("negated", False))
            for object_value, item_negated in split_coordinated_objects(
                predicate, str(raw["object"]), negated
            ):
                fact = ExtractedFact(
                    subject=self._entities.resolve(str(raw["subject"])),
                    predicate=predicate,
                    object=self._entities.resolve(object_value),
                    confidence=float(confidence),
                    valid_from=resolved_time.start,
                    valid_until=resolved_time.end,
                    time_precision=resolved_time.precision,
                    negated=item_negated,
                    single_valued=single_valued,
                )
                identity = (
                    fact.subject.casefold(),
                    fact.predicate,
                    fact.object.casefold(),
                    fact.valid_from,
                    fact.valid_until,
                    fact.negated,
                )
                if identity not in seen_facts:
                    facts.append(fact)
                    seen_facts.add(identity)
        return facts
