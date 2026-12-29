from __future__ import annotations

from difflib import SequenceMatcher
import re
from typing import Callable, Mapping, Optional

PREDICATE_ALIASES = {
    "based in": "lives_in",
    "city": "lives_in",
    "current city": "lives_in",
    "employer": "works_at",
    "invest in": "invests_in",
    "investing in": "invests_in",
    "invested in": "invests_in",
    "invests in": "invests_in",
    "investment": "invests_in",
    "job": "has_role",
    "job title": "has_role",
    "favourite food": "favourite_food",
    "favorite food": "favourite_food",
    "enjoys": "likes",
    "likes": "likes",
    "speaks": "speaks",
    "skills": "skilled_in",
    "skilled in": "skilled_in",
}

ENTITY_ALIASES = {
    "blr": "Bengaluru",
    "bangalore": "Bengaluru",
    "bengaluru": "Bengaluru",
    "bombay": "Mumbai",
    "bom": "Mumbai",
    "mumbai": "Mumbai",
    "madras": "Chennai",
    "maa": "Chennai",
    "chennai": "Chennai",
    "calcutta": "Kolkata",
    "kolkata": "Kolkata",
    "delhi": "Delhi",
    "new delhi": "Delhi",
    "hyd": "Hyderabad",
    "hyderabad": "Hyderabad",
}


class NormalizationError(ValueError):
    """Raised when a value cannot be normalized unambiguously."""


def normalize_predicate(
    value: str,
    allowed: set[str],
    allow_new: bool = False,
) -> str:
    key = " ".join(value.strip().lower().replace("-", " ").split())
    normalized = PREDICATE_ALIASES.get(key, key)
    slug = re.sub(r"\s+", "_", key)
    if slug in allowed:
        return slug
    if normalized in allowed:
        return normalized
    for alias, canonical in PREDICATE_ALIASES.items():
        alias_slug = re.sub(r"\s+", "_", alias)
        if canonical == normalized and alias_slug in allowed:
            return alias_slug
    if allow_new:
        if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", slug):
            return slug
    raise NormalizationError(f"unknown predicate: {value!r}")


class EntityResolver:
    def __init__(
        self,
        aliases: Optional[Mapping[str, str]] = None,
        fallback: Optional[Callable[[str], Optional[str]]] = None,
        threshold: float = 0.88,
    ) -> None:
        combined = dict(ENTITY_ALIASES)
        combined.update(aliases or {})
        self._aliases = {self._key(alias): canonical for alias, canonical in combined.items()}
        self._fallback = fallback
        self._threshold = threshold

    @staticmethod
    def _key(value: str) -> str:
        return " ".join(value.strip().lower().split())

    def resolve(self, value: str) -> str:
        key = self._key(value)
        if not key:
            raise NormalizationError("entity name cannot be empty")
        if key in self._aliases:
            return self._aliases[key]

        candidates = [
            (SequenceMatcher(None, key, alias).ratio(), canonical)
            for alias, canonical in self._aliases.items()
        ]
        if candidates:
            best_score, best_name = max(candidates)
            tied = [name for score, name in candidates if score == best_score]
            if best_score >= self._threshold and len(set(tied)) == 1:
                return best_name

        if self._fallback:
            resolved = self._fallback(value)
            if resolved:
                return resolved
        return value.strip()

