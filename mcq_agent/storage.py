"""
Module: storage.py
SQLite-backed persistence for pipeline runs, MCQs, and concept map cache.

Tables
------
runs          — one row per PipelineRun (metadata + aggregates).
mcqs          — one row per MCQ (passed + rejected) linked to a run.
concept_maps  — cached ConceptMap keyed by a composite hash of the source
               file, analyzer model, prompt, schema and settings.
               Avoids re-running the expensive Analyzer on unchanged inputs.

SQLite Primer (for first-time users)
-------------------------------------
SQLite is a file-based relational database — the entire database lives in a
single file (logs/runs.db by default).  No server needed, no installation
required; Python ships with the ``sqlite3`` module built in.

Key concepts:
  - Tables   : like spreadsheets with typed columns.
  - Rows     : individual records inserted via INSERT.
  - Queries  : SELECT statements that read and filter rows.
  - PRIMARY KEY : a column that uniquely identifies each row (like a dict key).
  - FOREIGN KEY : a column that references the PRIMARY KEY of another table,
                  enforcing referential integrity (a child row can't exist
                  without its parent).
  - conn.execute(sql, params) : runs a SQL statement; params are passed as a
                                tuple to prevent SQL injection.
  - conn.commit()             : saves all pending changes to disk.

The concept_maps table adds two new columns compared to previous versions:
  file_hash     TEXT  — MD5 hex digest of the source .md file content.
  concept_map_json TEXT — full ConceptMap serialised as JSON.

Lookup: if a run is about to call the Analyzer, we first check whether a row
exists in concept_maps with matching file_hash.  If it does, we deserialise
and return the cached map — zero API tokens spent.

Public API
----------
- init_db()              — create / migrate tables.
- log_run()              — insert a completed PipelineRun.
- get_run()              — reconstruct a PipelineRun by run_id.
- list_recent_runs()     — lightweight summary rows for CLI.
- concept_map_cache_key()   — composite cache key from its inputs.
- get_cached_concept_map()  — look up a ConceptMap by cache key.
- save_concept_map_cache()  — upsert a ConceptMap into the cache.
"""

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from .schemas import ConceptMap, CritiqueResult, MCQ, MCQConfig, PipelineRun

# ---------------------------------------------------------------------------
# DDL
# ---------------------------------------------------------------------------

_CREATE_RUNS = """
CREATE TABLE IF NOT EXISTS runs (
    run_id                TEXT PRIMARY KEY,
    timestamp             TEXT NOT NULL,
    input_file            TEXT NOT NULL,
    config_json           TEXT NOT NULL,
    generated_count       INTEGER NOT NULL,
    passed_count          INTEGER NOT NULL,
    total_input_tokens    INTEGER NOT NULL,
    total_output_tokens   INTEGER NOT NULL,
    cost_usd              REAL,          -- NULL = cost unknown (unpriced model)
    generation_number     INTEGER NOT NULL DEFAULT 0
);
"""

_CREATE_MCQS = """
CREATE TABLE IF NOT EXISTS mcqs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id          TEXT    NOT NULL,
    mcq_json        TEXT    NOT NULL,
    passed          INTEGER NOT NULL,
    critique_json   TEXT,
    question_number INTEGER,
    FOREIGN KEY (run_id) REFERENCES runs(run_id)
);
"""

# Concept map cache. The file_hash column holds the composite cache key
# (concept_map_cache_key), not a bare file MD5 — the column name is kept so
# existing databases and the GUI's "clear cache" keep working.
_CREATE_CONCEPT_MAPS = """
CREATE TABLE IF NOT EXISTS concept_maps (
    file_hash         TEXT PRIMARY KEY,
    source_file       TEXT NOT NULL,
    analyzer_model    TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    concept_map_json  TEXT NOT NULL
);
"""

# Generic cache for structured analysis results (per-chunk objectives, scope
# matches). cache_key is a sha256 over key_parts (source content, source mode,
# model, prompt and schema hashes, settings); kind says what payload holds.
_CREATE_ANALYSIS_CACHE = """
CREATE TABLE IF NOT EXISTS analysis_cache (
    cache_key     TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    key_parts     TEXT NOT NULL,
    payload_json  TEXT NOT NULL
);
"""

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _connect(db_path: Path) -> sqlite3.Connection:
    """Open a connection with foreign-key enforcement and Row factory."""
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.row_factory = sqlite3.Row
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Add any new columns / tables that didn't exist in earlier DB versions."""
    conn.execute(_CREATE_CONCEPT_MAPS)
    conn.execute(_CREATE_ANALYSIS_CACHE)
    # Add generation_number to runs if missing (introduced for cloud sync)
    try:
        conn.execute("ALTER TABLE runs ADD COLUMN generation_number INTEGER NOT NULL DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # column already exists
    # Add question_number to mcqs if missing
    try:
        conn.execute("ALTER TABLE mcqs ADD COLUMN question_number INTEGER")
    except sqlite3.OperationalError:
        pass  # column already exists
    # Inputs of the composite concept-map cache key (audit only)
    try:
        conn.execute("ALTER TABLE concept_maps ADD COLUMN cache_key_parts TEXT")
    except sqlite3.OperationalError:
        pass  # column already exists
    conn.commit()
    _make_cost_nullable(conn)


def _make_cost_nullable(conn: sqlite3.Connection) -> None:
    """Rebuild runs if cost_usd is still NOT NULL (databases created before
    unpriced models existed), so an unknown cost is stored as NULL rather than
    a made-up number. SQLite cannot drop a NOT NULL constraint in place."""
    columns = conn.execute("PRAGMA table_info(runs)").fetchall()
    if not any(c["name"] == "cost_usd" and c["notnull"] for c in columns):
        return
    names = ", ".join(c["name"] for c in columns)
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute(_CREATE_RUNS.replace("CREATE TABLE IF NOT EXISTS runs", "CREATE TABLE runs_new"))
        conn.execute(f"INSERT INTO runs_new ({names}) SELECT {names} FROM runs")
        conn.execute("DROP TABLE runs")
        conn.execute("ALTER TABLE runs_new RENAME TO runs")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def md5_of_file(file_path: Path) -> str:
    """Return the MD5 hex digest of *file_path* content."""
    return hashlib.md5(file_path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# Public API — lifecycle
# ---------------------------------------------------------------------------


def init_db(db_path: Path) -> None:
    """
    Create the database file and all tables if they do not already exist.
    Also runs migrations for databases created by older versions of the code.

    Args:
        db_path: Filesystem path to the SQLite database file.
                 Parent directories are created automatically.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(db_path) as conn:
        conn.execute(_CREATE_RUNS)
        conn.execute(_CREATE_MCQS)
        _migrate(conn)


# ---------------------------------------------------------------------------
# Public API — concept map cache
# ---------------------------------------------------------------------------


def concept_map_cache_key(parts: dict[str, Any]) -> str:
    """Stable key for the concept-map cache from its inputs (see analyzer.py)."""
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode("utf-8")).hexdigest()


def get_cached_concept_map(
    cache_key: str,
    db_path: Path,
) -> ConceptMap | None:
    """
    Return the cached ConceptMap stored under *cache_key*, or None on a miss.

    The key (``concept_map_cache_key``) covers the source file hash, the
    analyzer provider/model, the analyzer prompt, the ConceptMap schema and
    the generation settings — changing any of them misses the cache and
    triggers a fresh Analyzer call. It is stored in the ``file_hash`` column
    (the table's primary key); rows written before keys were composite hold a
    bare MD5 there and simply never match again.
    """
    if not db_path.exists():
        return None

    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT concept_map_json FROM concept_maps WHERE file_hash = ?",
            (cache_key,),
        ).fetchone()

    if row is None:
        return None

    return ConceptMap.model_validate_json(row["concept_map_json"])


def save_concept_map_cache(
    cache_key: str,
    key_parts: dict[str, Any],
    source_file: Path,
    concept_map: ConceptMap,
    analyzer_model: str,
    db_path: Path,
) -> None:
    """
    Upsert *concept_map* under *cache_key*; *key_parts* is stored for audit.

    Args:
        cache_key:      From concept_map_cache_key(key_parts).
        key_parts:      The inputs the key was derived from.
        source_file:    Path to the source file (for display).
        concept_map:    The ConceptMap to store.
        analyzer_model: The model name used to generate this map.
        db_path:        Path to the SQLite database.
    """
    from datetime import datetime, timezone

    init_db(db_path)

    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO concept_maps
                (file_hash, source_file, analyzer_model, created_at,
                 concept_map_json, cache_key_parts)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                cache_key,
                str(source_file),
                analyzer_model,
                datetime.now(tz=timezone.utc).isoformat(),
                concept_map.model_dump_json(),
                json.dumps(key_parts, sort_keys=True),
            ),
        )
        conn.commit()


def get_cached_analysis(cache_key: str, db_path: Path) -> dict | None:
    """Payload stored under *cache_key* in analysis_cache, or None on a miss."""
    if not db_path.exists():
        return None
    init_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute("SELECT payload_json FROM analysis_cache WHERE cache_key = ?",
                           (cache_key,)).fetchone()
    return None if row is None else json.loads(row["payload_json"])


def save_cached_analysis(cache_key: str, kind: str, key_parts: dict[str, Any],
                         payload: dict, db_path: Path) -> None:
    from datetime import datetime, timezone

    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO analysis_cache "
            "(cache_key, kind, created_at, key_parts, payload_json) VALUES (?, ?, ?, ?, ?)",
            (cache_key, kind, datetime.now(tz=timezone.utc).isoformat(),
             json.dumps(key_parts, sort_keys=True), json.dumps(payload)),
        )
        conn.commit()


# ---------------------------------------------------------------------------
# Public API — run persistence
# ---------------------------------------------------------------------------


def get_run_count(db_path: Path) -> int:
    """
    Return the number of runs already in the database.
    Used to assign a sequential run number (run_001, run_002, …).
    Returns 0 if the database does not yet exist.
    """
    if not db_path.exists():
        return 0
    with _connect(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) FROM runs").fetchone()
    return row[0] if row else 0


def get_total_accepted_count(db_path: Path) -> int:
    """
    Return the total number of accepted (passed=1) questions stored across
    all previous runs.  Used to assign globally-sequential question numbers:
    if 50 questions already exist, the next batch starts at 51.
    Returns 0 if the database does not exist or has no accepted questions.
    """
    if not db_path.exists():
        return 0
    with _connect(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) FROM mcqs WHERE passed = 1").fetchone()
    return row[0] if row else 0


def log_run(run: PipelineRun, db_path: Path) -> None:
    """
    Persist *run* to the database.

    Inserts one row into ``runs`` and one row per MCQ into ``mcqs``.

    Args:
        run:     The completed pipeline run to store.
        db_path: Path to the SQLite database.
    """
    init_db(db_path)

    half = run.total_tokens_used // 2
    total_input  = half
    total_output = run.total_tokens_used - half

    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO runs
                (run_id, timestamp, input_file, config_json,
                 generated_count, passed_count,
                 total_input_tokens, total_output_tokens, cost_usd,
                 generation_number)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run.run_id,
                run.timestamp.isoformat(),
                run.input_file,
                run.config.model_dump_json(),
                run.generated_count,
                run.passed_count,
                total_input,
                total_output,
                run.total_cost_usd,
                run.generation_number,
            ),
        )

        for mcq in run.final_mcqs:
            conn.execute(
                "INSERT INTO mcqs (run_id, mcq_json, passed, critique_json, question_number)"
                " VALUES (?, ?, ?, ?, ?)",
                (run.run_id, mcq.model_dump_json(), 1, None, mcq.question_number),
            )

        for mcq, critique in run.rejected_mcqs:
            conn.execute(
                "INSERT INTO mcqs (run_id, mcq_json, passed, critique_json, question_number)"
                " VALUES (?, ?, ?, ?, ?)",
                (run.run_id, mcq.model_dump_json(), 0, critique.model_dump_json(), None),
            )

        conn.commit()


def get_run(run_id: str, db_path: Path) -> PipelineRun | None:
    """
    Reconstruct and return a PipelineRun by its run_id.
    Returns None if not found.
    """
    if not db_path.exists():
        return None

    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()

        if row is None:
            return None

        mcq_rows = conn.execute(
            "SELECT mcq_json, passed, critique_json FROM mcqs WHERE run_id = ?",
            (run_id,),
        ).fetchall()

    config = MCQConfig.model_validate_json(row["config_json"])
    final_mcqs: list[MCQ] = []
    rejected_mcqs: list[tuple[MCQ, CritiqueResult]] = []

    for mcq_row in mcq_rows:
        mcq = MCQ.model_validate_json(mcq_row["mcq_json"])
        if mcq_row["passed"]:
            final_mcqs.append(mcq)
        else:
            critique_data = json.loads(mcq_row["critique_json"])
            # Rows written before these fields existed: unknown → failing values.
            critique_data.setdefault("defensible_answer_count", 0)
            critique_data.setdefault("answer_fully_supported", False)
            critique = CritiqueResult.model_validate(critique_data)
            rejected_mcqs.append((mcq, critique))

    concept_map = ConceptMap(
        concepts=[], relationships=[], procedures=[],
        code_examples=[], technical_facts=[],
    )

    from datetime import datetime
    return PipelineRun(
        run_id=row["run_id"],
        timestamp=datetime.fromisoformat(row["timestamp"]),
        input_file=row["input_file"],
        config=config,
        concept_map=concept_map,
        generated_count=row["generated_count"],
        passed_count=row["passed_count"],
        final_mcqs=final_mcqs,
        rejected_mcqs=rejected_mcqs,
        total_tokens_used=row["total_input_tokens"] + row["total_output_tokens"],
        total_cost_usd=row["cost_usd"],
        generation_number=row["generation_number"] if "generation_number" in row.keys() else 0,
    )


def list_recent_runs(db_path: Path, limit: int = 10) -> list[dict[str, Any]]:
    """Return lightweight summary rows for CLI display."""
    if not db_path.exists():
        return []

    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT run_id, timestamp, input_file,
                   generated_count, passed_count,
                   total_input_tokens + total_output_tokens AS total_tokens,
                   cost_usd
            FROM runs
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

    return [dict(row) for row in rows]
