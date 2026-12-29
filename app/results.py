"""Results card: recorded measurements plus live checks that never change data."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import psycopg
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

HERE = Path(__file__).resolve().parent
DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "host=localhost port=5433 dbname=memory user=memory password=memory",
)
router = APIRouter()

_AS_OF = ("SELECT object FROM facts_as_of('{0}', '{1}') "
          "WHERE subject = 'Priya' AND predicate = 'works_at'")
QUESTIONS = [
    ("Where does Priya work now?", "Zeta Labs",
     "SELECT object FROM current_facts WHERE subject = 'Priya' AND predicate = 'works_at'"),
    ("Where was Priya on 10 Aug 2026, as believed on 25 Aug?", "Infosys",
     _AS_OF.format("2026-08-10", "2026-08-25")),
    ("Same day, as believed on 10 Sep, after the correction?", "Zeta Labs",
     _AS_OF.format("2026-08-10", "2026-09-10")),
    ("Same day, as believed on 1 Mar, before Priya said anything?", "No answer",
     _AS_OF.format("2026-08-10", "2026-03-01")),
    ("What changed between 1 Jul and 1 Sep 2026?", "Infosys → Zeta Labs",
     "SELECT array_to_string(before_objects, ', ') || ' → ' || array_to_string(after_objects, ', ') "
     "FROM facts_changed_between('Priya', 'works_at', '2026-07-01', '2026-09-01')"),
]

# Explicit negative fact_ids keep the real fact_id sequence untouched.
_COPY = ("INSERT INTO facts (fact_id, subject_id, predicate_id, object_text, valid_period, sys_period, source_id) "
         "SELECT {id}, subject_id, {predicate}, 'Results check', valid_period, {believed}, {source} "
         "FROM facts WHERE fact_id = %(fact)s")
_LIKES = "(SELECT predicate_id FROM predicates WHERE name = 'likes')"
ATTACKS = [
    ("Add a second, contradictory answer for the same period", "23P01",
     _COPY.format(id=-1, predicate="predicate_id", believed="DEFAULT", source="source_id")
     .replace("sys_period, source_id) ", "source_id) ").replace("DEFAULT, ", "")),
    ("Edit a stored value in place", "23000",
     "UPDATE facts SET confidence = CASE WHEN confidence = 0.5 THEN 0.6 ELSE 0.5 END WHERE fact_id = %(fact)s"),
    ("Delete a stored fact", "23000", "DELETE FROM facts WHERE fact_id = %(fact)s"),
    ("Store a fact with no source message", "23502",
     _COPY.format(id=-2, predicate=_LIKES, believed="sys_period", source="NULL::bigint")),
]
_BACKDATE = _COPY.format(id=-3, predicate=_LIKES,
                         believed="tstzrange('2000-01-01', NULL)", source="source_id")
_OVERLAPS = """
    SELECT count(*) FROM facts a JOIN facts b USING (subject_id, predicate_id)
    WHERE a.fact_id < b.fact_id AND a.single_valued
      AND a.valid_period && b.valid_period AND a.sys_period && b.sys_period"""


def _questions(connection: psycopg.Connection[Any]) -> list[dict[str, Any]]:
    rows = []
    for question, expected, sql in QUESTIONS:
        found = [row[0] for row in connection.execute(sql).fetchall()]
        answer = ", ".join(found) or "No answer"
        rows.append({"question": question, "sql": sql, "expected": expected,
                     "answer": answer, "ok": answer == expected})
    return rows


def _attacks(connection: psycopg.Connection[Any]) -> list[dict[str, Any]]:
    target = connection.execute(
        "SELECT fact_id FROM facts WHERE single_valued AND upper_inf(sys_period) ORDER BY fact_id LIMIT 1"
    ).fetchone()
    if target is None:
        return []
    fact, rows = {"fact": target[0]}, []
    for action, expected, sql in ATTACKS:
        try:
            with connection.transaction():
                connection.execute(sql, fact)
            rows.append({"action": action, "ok": False, "result": "Accepted", "code": None})
        except psycopg.Error as exc:
            rows.append({"action": action, "ok": exc.sqlstate == expected,
                         "result": exc.diag.message_primary, "code": exc.sqlstate})
    with connection.transaction():
        connection.execute(_BACKDATE, fact)
        kept = connection.execute(
            "SELECT lower(sys_period) > now() - interval '1 day' FROM facts WHERE fact_id = -3").fetchone()[0]
    rows.append({"action": "Backdate when the system believed something", "ok": kept, "code": None,
                 "result": "Fake date ignored; the database stamped the real time" if kept else "Fake date accepted"})
    return rows


@router.get("/results.js", include_in_schema=False)
def script() -> FileResponse:
    return FileResponse(HERE / "results.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@router.get("/api/results")
def recorded() -> dict[str, Any]:
    """Numbers written by benchmarks/run_results.py."""
    return json.loads((HERE / "results.json").read_text())


@router.post("/api/results/checks")
def checks() -> dict[str, Any]:
    """Run the questions and integrity checks now. Everything is rolled back."""
    try:
        with psycopg.connect(DATABASE_URL) as connection:
            try:
                return {"questions": _questions(connection), "attacks": _attacks(connection),
                        "overlaps": connection.execute(_OVERLAPS).fetchone()[0]}
            finally:
                connection.rollback()
    except psycopg.Error as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
