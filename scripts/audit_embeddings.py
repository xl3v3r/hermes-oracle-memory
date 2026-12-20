#!/usr/bin/env python3
"""Audit that every row in the memory table is on the expected embedding model.

Two checks, both cheap:
  1. Provenance distribution  - one GROUP BY, no inference. Any model other than
     the expected one (or NULLs among rows written after provenance was enabled)
     is a regression.
  2. Random recompute sample  - 50 rows through VECTOR_EMBEDDING, ~10s. Catches
     rows whose stamp is right but whose vector is not (e.g. a corrupt write).

The turn, session and skill-use rows the provider stores without an embedding
on purpose (no search reads them) are counted apart and are not a problem.

It also says, without judging it, how many rows are longer than one embedding
window and how many of those are embedded in several windows (1.1.501):
`reembed_embeddings.py --mode parts` embeds the rest.

Prints one verdict line plus detail only when something is wrong, so it is safe
to run from cron: silence means healthy.

Exit codes: 0 = clean, 1 = problems found, 2 = could not audit.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("oracle-memory-audit")

_DEFAULT_MODEL = "BGE_BASE_EN_V1_5"
_DEFAULT_TABLE = "HERMES_AGENT_MEMORY"
_DEFAULT_SAMPLE = 50
_DEFAULT_TOL = 0.01
# How the provenance distribution labels the rows without an embedding on purpose.
_BY_DESIGN = "(none by design)"


try:  # helpers shared by the scripts (scripts/_common.py)
    from . import _common as common
except ImportError:  # run as a script, or imported with this directory on sys.path
    import _common as common  # type: ignore[no-redef]

load_env = common.load_env


def connect() -> Any:
    import oracledb

    return oracledb.connect(**common.connect_kwargs())


def model_distribution(cur: Any, table: str) -> tuple[list[tuple[str, int]], int]:
    """(model, rows) for every row that should carry an embedding, and the
    number of rows that have none on purpose. One scan, no inference."""
    by_design = common.unembedded_by_design_sql()
    cur.execute(f"""SELECT /*+ NO_PARALLEL */ model, COUNT(*) FROM (
                SELECT /*+ NO_PARALLEL */
                       CASE WHEN {by_design} THEN '{_BY_DESIGN}' ELSE NVL(embedding_model, '(NULL)') END AS model
                FROM {table})
            GROUP BY model""")  # nosec B608
    rows = [(str(m), int(n)) for m, n in cur.fetchall()]
    return [(m, n) for m, n in rows if m != _BY_DESIGN], sum(
        n for m, n in rows if m == _BY_DESIGN
    )


def recent_unstamped(cur: Any, table: str) -> int:
    """Rows that should carry an embedding, written after the newest stamped
    row, that have no model stamp."""
    cur.execute(
        f"""SELECT /*+ NO_PARALLEL */ COUNT(*) FROM {table}
            WHERE embedding_model IS NULL
              AND NOT {common.unembedded_by_design_sql()}
              AND created_at > (SELECT /*+ NO_PARALLEL */ MAX(created_at) FROM {table} WHERE embedding_model IS NOT NULL)"""
    )  # nosec B608
    return int(cur.fetchone()[0] or 0)


def long_rows(
    cur: Any, table: str, window: int, model: str
) -> tuple[int, int, int] | None:
    """(rows longer than the window, of those embedded in several windows by
    *model*, parts no row reads any more), or None when there is no parts
    table. No inference."""
    model = "".join(ch for ch in model if ch.isalnum() or ch == "_")
    parts = f"{table}_PARTS"
    stamp = "COALESCE(m.embedding_updated_at, m.created_at)"
    try:
        cur.execute(
            f"""SELECT /*+ NO_PARALLEL */ COUNT(*),
                       NVL(SUM(CASE WHEN EXISTS (SELECT 1 FROM {parts} p WHERE p.memory_id = m.memory_id
                                            AND p.row_stamp = {stamp}
                                            AND p.embedding_model = '{model}') THEN 1 ELSE 0 END), 0)
                FROM {table} m
                WHERE m.embedding IS NOT NULL AND NVL(m.role, 'fact') <> 'skill'
                  AND LENGTH(m.content) > :win""",  # nosec B608
            {"win": window},
        )
        total, covered = cur.fetchone()
        cur.execute(
            f"""SELECT /*+ NO_PARALLEL */ COUNT(*) FROM {parts} p WHERE NOT EXISTS (
                    SELECT 1 FROM {table} m WHERE m.memory_id = p.memory_id AND {stamp} = p.row_stamp)"""  # nosec B608
        )
        stale = cur.fetchone()[0]
    except Exception as e:
        if "ORA-00942" in str(e):
            return None
        raise
    return int(total or 0), int(covered or 0), int(stale or 0)


def run(args: argparse.Namespace) -> int:
    load_env(getattr(args, "env_file", None))
    # What the command line left open comes from the settings, read now that
    # --env-file and the options page are loaded.
    args.table = (
        getattr(args, "table", None)
        or os.environ.get("HERMES_ORACLE_TABLE")
        or _DEFAULT_TABLE
    )
    args.expected_model = (
        getattr(args, "expected_model", None)
        or os.environ.get("HERMES_ORACLE_ONNX_MODEL")
        or _DEFAULT_MODEL
    )
    # The recompute must embed what the provider embedded: its window.
    window = common.embed_window_chars()
    table = args.table.strip().upper()
    if not table.replace("_", "").isalnum():
        raise ValueError(f"Invalid table name: {args.table!r}")

    conn = connect()
    cur = conn.cursor()
    # never let auto-DOP touch this: the audit must stay serial and cheap
    for stmt in (
        "ALTER SESSION SET parallel_degree_policy = MANUAL",
        "ALTER SESSION DISABLE PARALLEL QUERY",
        "ALTER SESSION DISABLE PARALLEL DML",
    ):
        try:
            cur.execute(stmt)
        except Exception:
            pass

    problems: list[str] = []

    # ---- check 1: provenance distribution (no inference) --------------------
    dist, by_design = model_distribution(cur, table)
    total = sum(n for _m, n in dist)
    logger.info(
        "audit: %s rows, models: %s",
        f"{total:,}",
        ", ".join(f"{m}={n:,}" for m, n in dist),
    )
    if by_design:
        logger.info(
            "audit: %s rows without an embedding by design (turn, session and skill-use rows)",
            f"{by_design:,}",
        )
    if total == 0 and by_design == 0:
        logger.warning("AUDIT FAIL: table is empty")
        return 2
    for model, n in dist:
        if model != args.expected_model:
            problems.append(
                f"{n:,} rows carry embedding_model={model!r}, expected {args.expected_model!r}"
            )
    # NULLs are expected only for rows written before provenance existed; after
    # the plugin restart every new write should be stamped, so flag a nonzero
    # count of *recently written* unstamped rows.
    recent_null = recent_unstamped(cur, table)
    if recent_null:
        problems.append(
            f"{recent_null:,} rows written after provenance began still have NULL "
            "embedding_model - the deployed plugin may not be restarted yet"
        )

    # ---- long rows (information, never a problem) -----------------------------
    if common.embed_parts() > 1:
        found = long_rows(cur, table, window, args.expected_model)
        if found is None:
            logger.info(
                "audit: no table %s_PARTS: a row longer than %d characters is embedded by its first "
                "window alone",
                table,
                window,
            )
        else:
            long_total, in_windows, stale_parts = found
            logger.info(
                "audit: %s rows longer than one embedding window (%d characters): %s embedded in "
                "several windows, %s by the first alone%s",
                f"{long_total:,}",
                window,
                f"{in_windows:,}",
                f"{long_total - in_windows:,}",
                (
                    " (scripts/reembed_embeddings.py --mode parts embeds the rest)"
                    if long_total > in_windows
                    else ""
                ),
            )
            if stale_parts:
                logger.info(
                    "audit: %s parts of a text their row no longer holds (removed at the next write of parts)",
                    f"{stale_parts:,}",
                )

    # ---- check 2: random recompute sample ------------------------------------
    cur.execute(f"""SELECT /*+ NO_PARALLEL */ memory_id FROM (
                SELECT /*+ NO_PARALLEL */ memory_id FROM {table}
                WHERE embedding IS NOT NULL AND content IS NOT NULL
                ORDER BY DBMS_RANDOM.VALUE)
            WHERE ROWNUM <= {int(args.sample)}""")  # nosec B608
    ids = [r[0] for r in cur.fetchall()]
    mismatches = []
    for mid in ids:
        cur.execute(
            f"""SELECT /*+ NO_PARALLEL */ ROUND(VECTOR_DISTANCE(m.embedding,
                    VECTOR_EMBEDDING({args.expected_model} USING DBMS_LOB.SUBSTR(m.content, {window}, 1) AS DATA),
                    COSINE), 6)
                FROM {table} m WHERE m.memory_id = :mid""",  # nosec B608
            [mid],
        )
        d = cur.fetchone()[0]
        if d is None or d > args.tolerance:
            mismatches.append((mid, d))
    logger.info("audit: recomputed %d rows, %d mismatched", len(ids), len(mismatches))
    if mismatches:
        for mid, d in mismatches[:10]:
            problems.append(
                f"row {mid}: stored vector does not match {args.expected_model} (distance {d})"
            )

    conn.close()

    if problems:
        logger.error("AUDIT FAILED - %d problem(s):", len(problems))
        for p in problems:
            logger.error("  - %s", p)
        return 1
    logger.info(
        "AUDIT OK: all %s rows consistent on %s", f"{total:,}", args.expected_model
    )
    return 0


def main() -> None:
    p = argparse.ArgumentParser(
        description="Audit Oracle 26ai memory embeddings against the expected in-database model."
    )
    p.add_argument(
        "--table",
        default=None,
        help=f"memory table (default: HERMES_ORACLE_TABLE, else {_DEFAULT_TABLE})",
    )
    p.add_argument(
        "--expected-model",
        default=None,
        help=f"in-database model (default: HERMES_ORACLE_ONNX_MODEL, else {_DEFAULT_MODEL})",
    )
    p.add_argument(
        "--sample",
        type=int,
        default=_DEFAULT_SAMPLE,
        help="random rows to recompute (default 50)",
    )
    p.add_argument(
        "--tolerance",
        type=float,
        default=_DEFAULT_TOL,
        help="cosine distance above which a row counts as stale",
    )
    p.add_argument(
        "--quiet",
        action="store_true",
        help="print only problems (cron-friendly silence when healthy)",
    )
    p.add_argument(
        "--env-file",
        default=None,
        help="load OCI_DB_* settings from this KEY=VALUE file (default: environment only)",
    )
    args = p.parse_args()
    if args.quiet:
        logging.getLogger().setLevel(logging.ERROR)
    sys.exit(run(args))


if __name__ == "__main__":
    main()
