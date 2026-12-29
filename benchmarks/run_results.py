"""Measure this project's database layer and write app/results.json.

Uses two scratch databases (memory_bench, memory_race) that it creates and drops,
so the real "memory" database is never touched. Needs psql tools and pgbench on PATH.

    python benchmarks/run_results.py
"""
from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parent.parent
HOST, PORT = os.getenv("PGHOST", "localhost"), os.getenv("PGPORT", "5433")
USER, PASSWORD = os.getenv("PGUSER", "memory"), os.getenv("PGPASSWORD", "memory")
ENV = {**os.environ, "PGHOST": HOST, "PGPORT": PORT, "PGUSER": USER, "PGPASSWORD": PASSWORD}
PEOPLE, WORKERS, TRIALS, PAUSE = 4000, 4, 50, 0.05
SCHEMA = ["001_schema", "002_triggers", "003_functions_views", "004_seed", "005_phase3",
          "006_features", "008_remember_interval"]


def dsn(db: str) -> str:
    return f"host={HOST} port={PORT} dbname={db} user={USER} password={PASSWORD}"


def sh(*args: str) -> str:
    return subprocess.run(args, env=ENV, check=True, capture_output=True, text=True).stdout


def fresh(db: str) -> None:
    sh("dropdb", "--if-exists", "--force", db)
    sh("createdb", db)
    for name in SCHEMA:
        sh("psql", "-q", "-v", "ON_ERROR_STOP=1", "-d", db, "-f", str(ROOT / "db" / f"{name}.sql"))


# ---------- workload: every row is written through log_source() and remember() ----------
LOAD = """
DO $$
DECLARE p int; k int; i int; n int; vf timestamptz; s bigint; who text; val text;
  preds text[] := ARRAY['works_at','lives_in','has_role','likes','speaks'];
BEGIN
  PERFORM setseed(%(seed)s);
  FOR p IN %(lo)s..%(hi)s LOOP
    who := 'Person ' || p;
    FOR k IN 1..5 LOOP
      n := 1 + floor(random() * 6)::int;
      FOR i IN 1..n LOOP
        vf := timestamptz '2020-01-01 00:00+05:30' + ((i - 1) * 400 + random() * 300) * interval '1 day';
        PERFORM set_config('memory.txn_time', (vf + random() * 30 * interval '1 day')::text, false);
        s := log_source('bench-' || p || '-' || k, i, 'user', who || ' message', vf);
        val := CASE k WHEN 1 THEN 'Company ' WHEN 2 THEN 'City ' WHEN 3 THEN 'Role '
                      WHEN 4 THEN 'Hobby ' ELSE 'Language ' END || (1 + floor(random() * 100))::int;
        PERFORM remember(who, preds[k], val, s, vf);
      END LOOP;
    END LOOP;
  END LOOP;
END $$"""


def load() -> float:
    with psycopg.connect(dsn("memory_bench"), autocommit=True) as c:
        c.execute("SELECT ensure_entity(t || ' ' || g) FROM generate_series(1,100) g,"
                  " unnest(ARRAY['Company','City','Language']) t")

    def part(w: int) -> None:
        size = PEOPLE // WORKERS
        with psycopg.connect(dsn("memory_bench"), autocommit=True) as c:
            for lo in range(w * size + 1, (w + 1) * size + 1, 100):
                c.execute(psycopg.ClientCursor(c).mogrify(
                    LOAD, {"seed": lo / (PEOPLE + 1), "lo": lo, "hi": lo + 99}))

    start = time.time()
    with ThreadPoolExecutor(WORKERS) as pool:
        list(pool.map(part, range(WORKERS)))
    return time.time() - start


def dataset(seconds: float) -> dict:
    with psycopg.connect(dsn("memory_bench"), autocommit=True) as c:
        one = lambda q: c.execute(q).fetchone()[0]
        c.execute("VACUUM ANALYZE")
        return {
            "people": PEOPLE,
            "rows": one("SELECT count(*) FROM facts"),
            "believed": one("SELECT count(*) FROM facts WHERE upper_inf(sys_period)"),
            "current": one("SELECT count(*) FROM current_facts"),
            "single_valued": one("SELECT count(*) FROM facts WHERE single_valued"),
            "sources": one("SELECT count(*) FROM sources"),
            "table_mb": round(one("SELECT pg_relation_size('facts')") / 1048576, 1),
            "total_mb": round(one("SELECT pg_total_relation_size('facts')") / 1048576, 1),
            "violations": one(
                "SELECT count(*) FROM facts a JOIN facts b USING (subject_id, predicate_id)"
                " WHERE a.fact_id < b.fact_id AND a.single_valued"
                " AND a.valid_period && b.valid_period AND a.sys_period && b.sys_period"),
            "load_seconds": round(seconds, 1),
        }


# ---------- latency: the same statements the app sends ----------
QUERIES = {
    "Current fact": "SELECT * FROM current_facts WHERE lower(subject) = lower('Person ' || :p)"
                    " AND predicate = 'works_at' ORDER BY fact_id;",
    "As of two dates": "SELECT * FROM facts_as_of(timestamptz '2020-06-01' + :d * interval '1 day',"
                       " timestamptz '2020-06-01' + :k * interval '1 day')"
                       " WHERE lower(subject) = lower('Person ' || :p) AND predicate = 'works_at';",
    "Full history": "SELECT * FROM fact_history('Person ' || :p, 'works_at');",
    "Changed between": "SELECT * FROM facts_changed_between('Person ' || :p, 'works_at',"
                       " timestamptz '2020-06-01' + :d * interval '1 day', timestamptz '2026-06-01');",
}
WRITE = ("SELECT remember_interval('Person ' || :p, 'works_at', 'Company ' || :c, 1, now(), NULL, 0.9);")
SETS = f"\\set p random(1, {PEOPLE})\n\\set d random(1, 2000)\n\\set k random(1, 2000)\n\\set c random(1, 100)\n"


def pgbench(sql: str, seconds: int) -> float:
    with tempfile.NamedTemporaryFile("w", suffix=".sql") as f:
        f.write(SETS + sql + "\n")
        f.flush()
        out = sh("pgbench", "-n", "-c", "1", "-T", str(seconds), "-f", f.name, "memory_bench")
    if "number of failed transactions: 0 " not in out:
        raise RuntimeError(out)
    return round(float(re.search(r"latency average = ([\d.]+) ms", out).group(1)), 3)


def performance() -> dict:
    indexes = {
        "facts_subject_pred_idx": "ON facts (subject_id, predicate_id)",
        "facts_current_idx": "ON facts (subject_id, predicate_id) WHERE upper_inf(sys_period)",
        "facts_valid_gist": "ON facts USING gist (valid_period)",
        "facts_sys_gist": "ON facts USING gist (sys_period)",
    }
    steps = [("Constraint index only", []),
             ("Plus B-tree on person and predicate", ["facts_subject_pred_idx"]),
             ("All project indexes", [n for n in indexes if n != "facts_subject_pred_idx"])]
    rows = {q: [] for q in QUERIES}
    with psycopg.connect(dsn("memory_bench"), autocommit=True) as c:
        for name in indexes:
            c.execute(f"DROP INDEX {name}")
        for _, add in steps:
            for name in add:
                c.execute(f"CREATE INDEX {name} {indexes[name]}")
            c.execute("VACUUM ANALYZE facts")
            for q, sql in QUERIES.items():
                pgbench(sql, 1)  # warm the cache, result discarded
                rows[q].append(pgbench(sql, 2))
        definition = c.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint"
                               " WHERE conname = 'no_contradictory_beliefs'").fetchone()[0]
        writes = {"with": [], "without": []}
        pgbench(WRITE, 1)
        for _ in range(3):  # alternate, so table growth affects both sides equally
            writes["with"].append(pgbench(WRITE, 2))
            c.execute("ALTER TABLE facts DROP CONSTRAINT no_contradictory_beliefs")
            writes["without"].append(pgbench(WRITE, 2))
            c.execute(f"ALTER TABLE facts ADD CONSTRAINT no_contradictory_beliefs {definition}")
    mean = {k: round(sum(v) / len(v), 3) for k, v in writes.items()}
    return {"configs": [s[0] for s in steps],
            "queries": [{"name": q, "ms": ms} for q, ms in rows.items()],
            "write": {**mean, "runs": writes}}


# ---------- two writers racing to change one person's employer ----------
def naive(cur: psycopg.Cursor, person: str, company: str) -> None:
    """What application code does without the database's help: read, think, write."""
    cur.execute("SELECT fact_id, subject_id, predicate_id FROM facts f JOIN predicates p USING (predicate_id)"
                " WHERE p.name = 'works_at' AND upper_inf(sys_period)"
                " AND subject_id = (SELECT entity_id FROM entities WHERE canonical_name = %s)", (person,))
    fact, subject, predicate = cur.fetchone()
    time.sleep(PAUSE)
    cur.execute("UPDATE facts SET sys_period = tstzrange(lower(sys_period), now(), '[)') WHERE fact_id = %s", (fact,))
    cur.execute("INSERT INTO facts (subject_id, predicate_id, object_entity_id, valid_period, source_id)"
                " VALUES (%s, %s, ensure_entity(%s), '[2026-08-01,)', 1)", (subject, predicate, company))


def project(cur: psycopg.Cursor, person: str, company: str) -> None:
    cur.execute("SELECT remember_interval(%s, 'works_at', %s, 1, '2026-08-01', NULL, 0.9::real)", (person, company))
    time.sleep(PAUSE)


def race(label: str, level: str, writer, retry: bool, key: str) -> dict:
    outcomes: dict[str, int] = {}
    attempts, anomalies, lock = 0, 0, threading.Lock()

    def write(conn, person, company, delay):
        nonlocal attempts
        time.sleep(delay)
        for _ in range(6 if retry else 1):
            code = "commit"
            try:
                with conn.transaction(), conn.cursor() as cur:
                    writer(cur, person, company)
            except psycopg.Error as exc:
                code = exc.sqlstate
            with lock:
                attempts += 1
            if code == "commit":
                break
        with lock:
            outcomes[code] = outcomes.get(code, 0) + 1

    with psycopg.connect(dsn("memory_race"), autocommit=True) as admin, \
            psycopg.connect(dsn("memory_race"), autocommit=True) as a, \
            psycopg.connect(dsn("memory_race"), autocommit=True) as b:
        for conn in (a, b):
            conn.execute(f"SET default_transaction_isolation = '{level}'")
        for t in range(TRIALS):
            person = f"Racer {key}-{t}"
            admin.execute("SELECT remember(%s, 'works_at', 'Old Employer', 1, '2024-01-01')", (person,))
            threads = [threading.Thread(target=write, args=args) for args in
                       ((a, person, "Startup A", 0), (b, person, "Startup B", PAUSE / 5))]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
            anomalies += admin.execute(
                "SELECT count(*) > 1 FROM current_facts WHERE subject = %s AND predicate = 'works_at'",
                (person,)).fetchone()[0]
    return {"label": label, "isolation": level.upper(), "outcomes": outcomes,
            "attempts": round(attempts / (2 * TRIALS), 2), "anomalies": anomalies}


def concurrency() -> dict:
    fresh("memory_race")
    with psycopg.connect(dsn("memory_race"), autocommit=True) as c:
        for name in ("Startup A", "Startup B", "Old Employer"):
            c.execute("SELECT ensure_entity(%s)", (name,))
    rc, ser = "read committed", "serializable"
    rows = [race("Simple app code, rules on", rc, naive, False, "b"),
            race("Simple app code, rules on", ser, naive, False, "c"),
            race("remember_interval(), as in this app", rc, project, False, "d"),
            race("remember_interval()", ser, project, False, "e"),
            race("remember_interval() with retry", ser, project, True, "f")]
    with psycopg.connect(dsn("memory_race"), autocommit=True) as c:
        c.execute("ALTER TABLE facts DROP CONSTRAINT no_contradictory_beliefs")
        c.execute("DROP TRIGGER trg_facts_before_update ON facts")
    rows.insert(0, race("Simple app code, rules removed", rc, naive, False, "a"))
    return {"trials": TRIALS, "rows": rows}


def machine() -> str:
    if platform.system() == "Darwin":
        chip = sh("sysctl", "-n", "machdep.cpu.brand_string").strip()
        return f"{chip}, {int(sh('sysctl', '-n', 'hw.memsize')) // 2**30} GB RAM"
    return f"{platform.machine()}, {os.cpu_count()} CPUs"


def main() -> None:
    started = time.time()
    try:
        fresh("memory_bench")
        # Race outcomes do not depend on speed, so they can run while the data loads.
        with ThreadPoolExecutor(2) as pool:
            racing, loading = pool.submit(concurrency), pool.submit(load)
            seconds, races = loading.result(), racing.result()
        print(f"loaded and raced: {time.time() - started:.0f}s", flush=True)
        data = dataset(seconds)
        result = {"measured_on": date.today().isoformat(), "machine": machine(),
                  "postgres": sh("psql", "-Atd", "memory_bench", "-c", "SHOW server_version").split()[0],
                  "dataset": data, "concurrency": races, "performance": performance()}
    finally:
        for db in ("memory_bench", "memory_race"):
            sh("dropdb", "--if-exists", "--force", db)
    (ROOT / "app" / "results.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=1))
    print(f"total {time.time() - started:.0f}s")


if __name__ == "__main__":
    main()
