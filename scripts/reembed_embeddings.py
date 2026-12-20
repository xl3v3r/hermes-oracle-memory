#!/usr/bin/env python3
"""Re-embed / verify embeddings in the Oracle 26ai memory table using ONLY the
in-database ONNX model. No external provider is ever contacted.

Why this exists (figures measured on a 2 OCPU Autonomous Database):
  * Embeddings are computed in the database and nowhere else. (The earlier
    scripts/backfill_embeddings.py sent row text to an external API; it was
    removed in 1.1.2. Use `--mode nulls` here instead.)
  * ADB runs `parallel_degree_policy=AUTO` (Exadata auto-DOP). A statement that
    scans this table for >~10s gets parallelised even though the table is
    DEGREE 1; the PX slaves then stall forever in `PX Deq Credit: send blkd`
    while the coordinator waits in `PX Deq: Execution Msg`. That is the
    "bulk re-embed hangs" bug. Every session here forces serial execution and
    aborts if a PX slave appears.
  * In-database ONNX inference is ~185 ms/row and is the ONLY significant cost
    (writing vectors runs ~2,700 rows/s). Throughput scales with CONCURRENT
    SESSIONS, not batch size - measured on this shape:
        1 worker  3.4 rows/s   2 workers  4.9 rows/s
        4 workers 8.4 rows/s   8 workers  9.1 rows/s but hits ORA-04036
                                           (PGA_AGGREGATE_LIMIT)
    So 4 is the practical ceiling and the default is 3, leaving headroom for the
    live gateway, which also embeds on write.
  * Batching the inference itself does NOT help: the plugin's UNION ALL binds
    trick measured 6.1 rows/s against 5.3 for a set-based UPDATE.

Modes
  verify   read-only; reports how many rows already match the internal model
  stale    recomputes and rewrites only rows whose stored vector differs (MERGE)
  reembed  blind rewrite of every row in range (use only for a model migration)
  nulls    backfills and stamps rows missing embeddings or model provenance
  parts    embeds the windows after the first of rows longer than one
           embedding window (the provider does this for every row it writes
           since 1.1.501; this mode is for the rows that were stored before,
           and for rows another host's older plugin rewrote). One session,
           one row a transaction. --dry-run counts and writes nothing;
           --rewrite also embeds the rows whose windows are current.

The turn, session and skill-use rows the provider stores without an embedding
on purpose (no search reads them) are left as they are by nulls and reembed.

Each worker owns a disjoint MEMORY_ID range, pages by keyset and commits per
batch, so the job is interruptible and resumable via --checkpoint --resume.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("reembed_embeddings")

_DEFAULT_MODEL = "BGE_BASE_EN_V1_5"
_DEFAULT_TABLE = "HERMES_AGENT_MEMORY"
_DEFAULT_BATCH = 500
_DEFAULT_TOL = 0.01
_DEFAULT_WORKERS = 3


def _embed_window_chars() -> int:
    """The provider's embedding window (scripts/_common.py,
    embed_window_chars). Read at use, after --env-file and the options page
    are loaded; an explicit --embed-chars wins."""
    return _EMBED_CHARS_OVERRIDE or common.embed_window_chars()


# Set by --embed-chars: the window given on the command line.
_EMBED_CHARS_OVERRIDE = 0
_PGA_ERR = "ORA-04036"


try:  # helpers shared by the scripts (scripts/_common.py)
    from . import _common as common
except ImportError:  # run as a script, or imported with this directory on sys.path
    import _common as common  # type: ignore[no-redef]

load_env = common.load_env


def connect() -> Any:
    import oracledb

    return oracledb.connect(**common.connect_kwargs())


def guard_serial(cur: Any) -> None:
    """Force serial execution. ADB auto-DOP is what hangs VECTOR_EMBEDDING work."""
    for stmt in (
        "ALTER SESSION SET parallel_degree_policy = MANUAL",
        "ALTER SESSION DISABLE PARALLEL QUERY",
        "ALTER SESSION DISABLE PARALLEL DML",
    ):
        try:
            cur.execute(stmt)
        except Exception as e:  # pragma: no cover - privileges vary
            logger.debug("could not run %r: %s", stmt, e)


# Set once the PX check turned out to be impossible for this database user.
_PX_CHECK_UNAVAILABLE: set[str] = set()
_NO_ACCESS = ("ORA-00942", "ORA-01031")  # view not visible / insufficient privileges


def assert_no_px(cur: Any) -> None:
    """Abort when parallel-execution slaves work for this session. The check
    reads V$PX_SESSION; a user who may not read it (most users other than an
    Autonomous Database admin) cannot be checked, and guard_serial() has
    already switched parallel execution off for the session."""
    if _PX_CHECK_UNAVAILABLE:
        return
    try:
        cur.execute(
            "SELECT /*+ NO_PARALLEL */ COUNT(*) FROM v$px_session "
            "WHERE qcsid = TO_NUMBER(SYS_CONTEXT('USERENV', 'SID')) "
            "  AND sid != TO_NUMBER(SYS_CONTEXT('USERENV', 'SID'))"
        )
        px = cur.fetchone()[0]
    except Exception as first:
        try:
            if any(code in str(first) for code in _NO_ACCESS):
                raise first
            cur.execute("SELECT /*+ NO_PARALLEL */ COUNT(*) FROM v$px_session")
            px = cur.fetchone()[0]
        except Exception as e:
            if not any(code in str(e) for code in _NO_ACCESS):
                raise
            _PX_CHECK_UNAVAILABLE.add("no access")
            logger.info(
                "this database user cannot read V$PX_SESSION, so the parallel-execution check is skipped "
                "(parallel execution is disabled for the session)"
            )
            return
    if px:
        raise RuntimeError(
            f"{px} PX slave session(s) appeared - parallel execution is active and this "
            "statement is at risk of the PX Deq Credit hang. Aborting before it stalls."
        )


def content_expr(alias: str) -> str:
    # exactly what the plugin embeds: the first _embed_window_chars()
    # characters of the content
    return f"DBMS_LOB.SUBSTR({alias}.content,{_embed_window_chars()},1)"


def partition_bounds(
    table: str, workers: int, nulls_only: bool = False
) -> list[str | None]:
    """workers+1 MEMORY_ID boundaries splitting the table into equal ranges."""
    if workers <= 1:
        return [None, None]
    conn = connect()
    cur = conn.cursor()
    guard_serial(cur)
    where = (
        f"WHERE (embedding IS NULL OR embedding_model IS NULL) AND NOT {common.unembedded_by_design_sql()}"
        if nulls_only
        else "WHERE embedding IS NOT NULL"
    )
    cur.execute(
        f"""SELECT MAX(memory_id) FROM (
              SELECT /*+ NO_PARALLEL */ memory_id,
                     NTILE(:n) OVER (ORDER BY memory_id) g
              FROM {table} {where})
            GROUP BY g ORDER BY g""",  # nosec B608
        [workers],
    )
    highs = [r[0] for r in cur.fetchall() if r[0] is not None]
    bounds: list[str | None] = [None, *highs]
    if len(bounds) == 1:
        bounds.append(None)
    cur.close()
    conn.close()
    return bounds


class Counters:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.scanned = 0
        self.matched = 0
        self.mismatched = 0
        self.written = 0
        self.failed = 0

    def add(self, **kw: int) -> None:
        with self.lock:
            for k, v in kw.items():
                setattr(self, k, getattr(self, k) + v)

    def snapshot(self) -> dict[str, int]:
        with self.lock:
            return {
                "scanned": self.scanned,
                "matched": self.matched,
                "mismatched": self.mismatched,
                "written": self.written,
                "failed": self.failed,
            }


def run_worker(
    idx: int,
    lo: str | None,
    hi: str,
    args: argparse.Namespace,
    model: str,
    table: str,
    counters: Counters,
    state: dict[str, Any],
    stop: threading.Event,
) -> None:
    conn = connect()
    cur = conn.cursor()
    guard_serial(cur)

    last = state.get("last_memory_id") if args.resume else None
    if last is None:
        last = lo

    # Rows without an embedding on purpose: never filled (nulls, reembed).
    keep_unembedded = f"NOT {common.unembedded_by_design_sql('m')}"
    strikes = 0
    try:
        while not stop.is_set():
            if args.mode == "nulls":
                clauses = [
                    "(m.embedding IS NULL OR m.embedding_model IS NULL)",
                    "m.content IS NOT NULL",
                    keep_unembedded,
                ]
            else:
                clauses = ["m.embedding IS NOT NULL", "m.content IS NOT NULL"]
            binds: list[Any] = []
            if last is not None:
                clauses.append("m.memory_id > :last")
                binds.append(last)
            clauses.append("m.memory_id <= :hi")
            binds.append(hi)
            inner = (
                f"SELECT /*+ NO_PARALLEL(m) */ m.memory_id, m.content FROM {table} m "
                f"WHERE {' AND '.join(clauses)} ORDER BY m.memory_id"
            )
            sql = f"SELECT /*+ NO_PARALLEL */ memory_id, content FROM ({inner}) WHERE ROWNUM <= :n"
            try:
                cur.execute(sql, binds + [args.batch_size])
                rows = cur.fetchall()
                if not rows:
                    break
                batch_lo, batch_hi = rows[0][0], rows[-1][0]

                if args.mode == "verify":
                    cur.execute(
                        f"""SELECT /*+ NO_PARALLEL */ COUNT(*),
                                   SUM(CASE WHEN VECTOR_DISTANCE(m.embedding,
                                         VECTOR_EMBEDDING({model} USING {content_expr('m')} AS DATA),
                                         COSINE) <= :tol THEN 1 ELSE 0 END)
                            FROM {table} m
                            WHERE m.memory_id >= :lo AND m.memory_id <= :hi
                              AND m.embedding IS NOT NULL AND m.content IS NOT NULL""",  # nosec B608
                        [args.tolerance, batch_lo, batch_hi],
                    )
                    n, ok = cur.fetchone()
                    n, ok = n or 0, ok or 0
                    counters.add(scanned=n, matched=ok, mismatched=n - ok)
                elif args.mode == "nulls":
                    cur.execute(
                        f"""UPDATE /*+ NO_PARALLEL(m) */ {table} m
                               SET m.embedding = VECTOR_EMBEDDING({model} USING {content_expr('m')} AS DATA),
                                   m.embedding_model = :model,
                                   m.embedding_updated_at = SYSTIMESTAMP
                             WHERE m.memory_id >= :lo AND m.memory_id <= :hi
                               AND (m.embedding IS NULL OR m.embedding_model IS NULL)
                               AND m.content IS NOT NULL
                               AND {keep_unembedded}""",  # nosec B608
                        [model, batch_lo, batch_hi],
                    )
                    counters.add(written=cur.rowcount or 0, scanned=len(rows))
                    conn.commit()
                elif args.mode == "reembed":
                    cur.execute(
                        f"""UPDATE /*+ NO_PARALLEL(m) */ {table} m
                               SET m.embedding = VECTOR_EMBEDDING({model} USING {content_expr('m')} AS DATA),
                                   m.embedding_model = :model,
                                   m.embedding_updated_at = SYSTIMESTAMP
                             WHERE m.memory_id >= :lo AND m.memory_id <= :hi
                               AND m.content IS NOT NULL
                               AND {keep_unembedded}""",  # nosec B608
                        [model, batch_lo, batch_hi],
                    )
                    counters.add(written=cur.rowcount or 0, scanned=len(rows))
                    conn.commit()
                else:  # stale: one ONNX evaluation per row, writes only what differs
                    cur.execute(
                        f"""MERGE /*+ NO_PARALLEL */ INTO {table} t
                            USING (SELECT /*+ NO_PARALLEL */ m.memory_id AS memory_id,
                                          VECTOR_EMBEDDING({model} USING {content_expr('m')} AS DATA) AS newvec,
                                          m.embedding AS oldvec
                                     FROM {table} m
                                    WHERE m.memory_id >= :lo AND m.memory_id <= :hi
                                      AND m.embedding IS NOT NULL AND m.content IS NOT NULL) s
                               ON (t.memory_id = s.memory_id)
                            WHEN MATCHED THEN UPDATE SET t.embedding = s.newvec,
                                                         t.embedding_model = :model,
                                                         t.embedding_updated_at = SYSTIMESTAMP
                                 WHERE VECTOR_DISTANCE(s.oldvec, s.newvec, COSINE) > :tol""",  # nosec B608
                        [batch_lo, batch_hi, model, args.tolerance],
                    )
                    counters.add(written=cur.rowcount or 0, scanned=len(rows))
                    conn.commit()
            except Exception as e:
                # ORA-04036 can strike the WRITE, not just the read. A worker that
                # dies here leaves its whole range unfinished while the run still
                # reports "done" - a silent partial pass. Back off and retry.
                if _PGA_ERR in str(e) and strikes < args.pga_max_retries:
                    strikes += 1
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    wait = min(30 * strikes, 180)
                    logger.warning(
                        "worker %d: ORA-04036, backing off %ds (strike %d/%d)",
                        idx,
                        wait,
                        strikes,
                        args.pga_max_retries,
                    )
                    stop.wait(wait)
                    continue
                raise

            strikes = 0
            last = batch_hi
            state["last_memory_id"] = last
            assert_no_px(cur)
    except Exception as e:
        counters.add(failed=1)
        logger.error("worker %d aborted: %s", idx, e)
    finally:
        cur.close()
        conn.close()


def run_parts(args: argparse.Namespace, table: str, model: str) -> int:
    """--mode parts: the windows after the first, for long rows that have
    none that count. What is written is what the provider writes
    (_write_parts): the row is locked, its text read, its old parts removed
    and the new ones stored with the row's stamp, one row a transaction.
    Returns 0, 1 when a window could not be embedded, 2 when it cannot run."""
    win, windows = _embed_window_chars(), common.embed_parts()
    if windows <= 1:
        logger.error(
            "not started: HERMES_ORACLE_EMBED_PARTS is 1, so a long row is embedded by its first window alone"
        )
        return 2
    parts = f"{table}_PARTS"
    stamp = "COALESCE(m.embedding_updated_at, m.created_at)"
    conn = connect()
    cur = conn.cursor()
    guard_serial(cur)
    try:
        cur.execute(
            f"SELECT /*+ NO_PARALLEL */ 1 FROM {parts} WHERE 1 = 0"
        )  # nosec B608
        have_table = True
    except Exception as e:
        if "ORA-00942" not in str(e):
            raise
        have_table = False
    where = "m.embedding IS NOT NULL AND NVL(m.role, 'fact') <> 'skill' AND LENGTH(m.content) > :win"
    if have_table and not getattr(args, "rewrite", False):
        where += (
            f" AND NOT EXISTS (SELECT 1 FROM {parts} p "
            f"WHERE p.memory_id = m.memory_id AND p.row_stamp = {stamp} "
            f"AND p.embedding_model = '{model}')"
        )
    cur.execute(
        f"SELECT /*+ NO_PARALLEL */ m.memory_id, LENGTH(m.content) FROM {table} m "  # nosec B608
        f"WHERE {where} ORDER BY m.memory_id",
        {"win": win},
    )
    todo = [(str(m), int(n or 0)) for m, n in cur.fetchall()]
    if getattr(args, "limit", None):
        todo = todo[: int(args.limit)]
    planned = sum(len(common.part_starts(n, windows, win)) for _, n in todo)
    logger.info(
        "parts: %d long row(s) to embed in %d more window(s) (window %d characters, at most %d windows a row)",
        len(todo),
        planned,
        win,
        windows,
    )
    if getattr(args, "dry_run", False):
        logger.info("parts: dry run, nothing written")
        conn.close()
        return 0
    if not todo:
        conn.close()
        return 0
    if not have_table:
        ddl = common.parts_ddl(table)
        if (
            os.environ.get("HERMES_ORACLE_SCHEMA_POLICY", "").strip().upper()
            == "REQUIRE_EXISTING"
        ):
            logger.error(
                "not started: no table %s, and HERMES_ORACLE_SCHEMA_POLICY=REQUIRE_EXISTING forbids "
                "creating it. Create it: %s",
                parts,
                " ".join(ddl.split()),
            )
            conn.close()
            return 2
        cur.execute(ddl)
        logger.info("parts: created %s", parts)
    insert = (
        f"INSERT /*+ NO_PARALLEL */ INTO {parts} "  # nosec B608
        "(memory_id, part_index, embedding, embedding_model, row_stamp) "
        f"VALUES (:id, :k, VECTOR_EMBEDDING({model} USING :e AS DATA), :m, "
        f"(SELECT COALESCE(embedding_updated_at, created_at) FROM {table} WHERE memory_id = :id))"
    )
    rows = written = failed = 0
    t0 = time.time()
    for mid, _ in todo:
        cur.execute(
            f"SELECT /*+ NO_PARALLEL */ content FROM {table} "  # nosec B608
            "WHERE memory_id = :id AND embedding IS NOT NULL AND NVL(role, 'fact') <> 'skill' FOR UPDATE",
            {"id": mid},
        )
        row = cur.fetchone()
        if not row:  # deleted, or without a vector, since the list was read
            conn.rollback()
            continue
        text = row[0].read() if hasattr(row[0], "read") else str(row[0] or "")
        cur.execute(
            f"DELETE /*+ NO_PARALLEL */ FROM {parts} WHERE memory_id = :id",
            {"id": mid},  # nosec B608
        )
        starts = common.part_starts(len(text), windows, win)
        if starts:
            cur.executemany(
                insert,
                [
                    {"id": mid, "k": k, "e": text[s : s + win], "m": model}
                    for k, s in enumerate(starts, 1)
                ],
                batcherrors=True,
            )
            errors = list(cur.getbatcherrors() or [])
            if errors:
                failed += len(errors)
                first = (
                    str(getattr(errors[0], "message", errors[0])).strip().splitlines()
                )
                logger.warning(
                    "parts: %d of the %d later windows of %s were not embedded (%s)",
                    len(errors),
                    len(starts),
                    mid,
                    (first or ["error"])[0][:200],
                )
            written += len(starts) - len(errors)
        conn.commit()
        rows += 1
        if rows % 25 == 0:
            logger.info(
                "parts: %d/%d rows, %d windows, %.1f windows/s",
                rows,
                len(todo),
                written,
                written / max(0.001, time.time() - t0),
            )
    # Parts of a text a row no longer holds, or of a row that is gone.
    cur.execute(
        f"DELETE /*+ NO_PARALLEL */ FROM {parts} p WHERE NOT EXISTS ("  # nosec B608
        f"SELECT 1 FROM {table} m WHERE m.memory_id = p.memory_id AND {stamp} = p.row_stamp)"
    )
    stale = cur.rowcount
    conn.commit()
    conn.close()
    logger.info(
        "parts: done. %d row(s), %d window(s) embedded, %d not embedded, %d stale part(s) removed, %.0fs",
        rows,
        written,
        failed,
        stale,
        time.time() - t0,
    )
    return 1 if failed else 0


def eta_text(total_rows: int, scanned: int, rate: float) -> str:
    """ETA for the progress line. The row count comes from --total-rows; without
    one (or before the first row) there is nothing to estimate from."""
    if not total_rows or total_rows <= 0 or not rate or rate <= 0:
        return "eta n/a"
    return f"eta {max(0.0, (total_rows - scanned) / rate / 60):.1f} min"


def _resolve_settings(args: argparse.Namespace) -> str:
    """Load --env-file and the options page, then fill what the command line
    left open from them. Returns why a run that writes vectors must not
    start, or ""."""
    global _EMBED_CHARS_OVERRIDE
    load_env(getattr(args, "env_file", None))
    args.table = (
        getattr(args, "table", None)
        or os.environ.get("HERMES_ORACLE_TABLE")
        or _DEFAULT_TABLE
    )
    args.onnx_model = (
        getattr(args, "onnx_model", None)
        or os.environ.get("HERMES_ORACLE_ONNX_MODEL")
        or _DEFAULT_MODEL
    )
    given = getattr(args, "embed_chars", None)
    _EMBED_CHARS_OVERRIDE = max(100, min(8000, int(given))) if given else 0
    if (
        common.SETTINGS_STATE == "unreadable"
        and not _EMBED_CHARS_OVERRIDE
        and not os.environ.get("HERMES_ORACLE_EMBED_TEXT_CHARS", "").strip()
    ):
        return (
            "the embedding window is not known here: the options page may set it and could not "
            "be read. Give it with --embed-chars N or HERMES_ORACLE_EMBED_TEXT_CHARS, or run "
            "the script with the interpreter of the plugin's own environment."
        )
    return ""


def run(args: argparse.Namespace) -> int:
    refusal = _resolve_settings(args)
    if refusal and getattr(args, "mode", "verify") != "verify":
        logger.error("not started: %s", refusal)
        return 2
    table = args.table.strip().upper()
    if not re.match(r"^[A-Z0-9_$]+$", table):
        raise ValueError(f"Invalid Oracle table name: {args.table!r}")
    model = re.sub(r"[^A-Za-z0-9_]", "", args.onnx_model or "")
    if not model:
        raise ValueError("Invalid ONNX model name")
    if getattr(args, "mode", "verify") == "parts":
        return run_parts(args, table, model)

    checkpoint = Path(args.checkpoint).expanduser() if args.checkpoint else None
    saved: dict[str, Any] = {}
    if checkpoint and checkpoint.exists():
        try:
            saved = json.loads(checkpoint.read_text(encoding="utf-8"))
            logger.info("loaded checkpoint %s (mode=%s)", checkpoint, saved.get("mode"))
        except Exception as e:
            logger.warning("ignoring unreadable checkpoint %s: %s", checkpoint, e)

    if args.mode == "nulls":
        if args.batch_size > 25:
            logger.info(
                "mode=nulls: capping batch size from %d to 25 to stay strictly below Auto DOP threshold (~10s)",
                args.batch_size,
            )
            args.batch_size = 25
        if args.workers != 1:
            logger.info(
                "mode=nulls: enforcing workers=1 for strictly serial execution to prevent Auto-DOP hangs (was %d)",
                args.workers,
            )
            args.workers = 1
    bounds = partition_bounds(table, args.workers, nulls_only=(args.mode == "nulls"))
    # The partition is a snapshot; rows inserted while the job runs would sort
    # above the last boundary and be skipped. Extend the final range to a
    # sentinel that sorts above every MEMORY_ID form in use.
    if bounds:
        bounds[-1] = args.hi_sentinel
    logger.info(
        "table=%s mode=%s model=%s workers=%d total_rows=%d",
        table,
        args.mode,
        model,
        args.workers,
        args.total_rows,
    )

    counters = Counters()
    stop = threading.Event()
    states: list[dict[str, Any]] = []
    threads: list[threading.Thread] = []
    for i in range(len(bounds) - 1):
        st = dict((saved.get("workers") or {}).get(str(i), {}))
        st.setdefault("last_memory_id", None)
        states.append(st)
        threads.append(
            threading.Thread(
                target=run_worker,
                args=(
                    i,
                    bounds[i],
                    bounds[i + 1],
                    args,
                    model,
                    table,
                    counters,
                    st,
                    stop,
                ),
                name=f"reembed-{i}",
                daemon=True,
            )
        )

    t_start = time.time()
    for t in threads:
        t.start()

    def write_checkpoint() -> None:
        if not checkpoint:
            return
        checkpoint.parent.mkdir(parents=True, exist_ok=True)
        checkpoint.write_text(
            json.dumps(
                {
                    "mode": args.mode,
                    "workers": {str(i): st for i, st in enumerate(states)},
                }
            ),
            encoding="utf-8",
        )

    while any(t.is_alive() for t in threads):
        time.sleep(30)
        snap = counters.snapshot()
        el = time.time() - t_start
        rate = snap["scanned"] / el if el else 0
        logger.info(
            "scanned=%d matched=%d mismatched=%d written=%d failed=%d  %.1f rows/s  %s",
            snap["scanned"],
            snap["matched"],
            snap["mismatched"],
            snap["written"],
            snap["failed"],
            rate,
            eta_text(args.total_rows, snap["scanned"], rate),
        )
        write_checkpoint()
        if args.limit and snap["scanned"] >= args.limit:
            logger.info("reached --limit %d", args.limit)
            stop.set()
            break

    stop.set()
    for t in threads:
        t.join(timeout=120)
    write_checkpoint()

    snap = counters.snapshot()
    el = time.time() - t_start
    logger.info("done: %s", snap)
    logger.info("elapsed %.1f min (%.2f h)", el / 60, el / 3600)
    if snap["written"] and common.embed_parts() > 1:
        # A row whose vector was written has a new stamp, and the later
        # windows of a long row count only under the row's stamp.
        logger.info(
            "%d row(s) were rewritten: run --mode parts to embed the later windows of the long ones again",
            snap["written"],
        )
    return 1 if snap["failed"] else 0


def main() -> None:
    p = argparse.ArgumentParser(
        description="Re-embed/verify Oracle 26ai memory embeddings using only the in-database ONNX model."
    )
    p.add_argument(
        "--table",
        default=None,
        help=f"memory table (default: HERMES_ORACLE_TABLE, else {_DEFAULT_TABLE})",
    )
    p.add_argument(
        "--mode",
        choices=("verify", "stale", "reembed", "nulls", "parts"),
        default="verify",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="--mode parts: count the rows and windows, write nothing",
    )
    p.add_argument(
        "--rewrite",
        action="store_true",
        help="--mode parts: also embed the rows whose windows are current",
    )
    p.add_argument(
        "--onnx-model",
        default=None,
        help=f"in-database model (default: HERMES_ORACLE_ONNX_MODEL, else {_DEFAULT_MODEL})",
    )
    p.add_argument(
        "--embed-chars",
        type=int,
        default=None,
        help="embedding window in characters, 100-8000 (default: HERMES_ORACLE_EMBED_TEXT_CHARS, "
        "else the options page, else 1200); it must be the provider's",
    )
    p.add_argument("--batch-size", type=int, default=_DEFAULT_BATCH)
    p.add_argument(
        "--workers",
        type=int,
        default=_DEFAULT_WORKERS,
        help="concurrent sessions; 4 is the measured ceiling, 8 hits ORA-04036",
    )
    p.add_argument(
        "--tolerance",
        type=float,
        default=_DEFAULT_TOL,
        help="cosine distance above which a stored vector counts as stale",
    )
    p.add_argument(
        "--limit", type=int, default=None, help="stop after roughly this many rows"
    )
    p.add_argument(
        "--total-rows",
        type=int,
        default=0,
        help="rows the run will scan, for the ETA in the progress line only (default: no ETA)",
    )
    p.add_argument(
        "--hi-sentinel",
        default="zzzzzzzzzzzzzzzzzzzz",
        help="upper bound for the final worker so rows inserted mid-run are covered",
    )
    p.add_argument(
        "--pga-max-retries",
        type=int,
        default=5,
        help="ORA-04036 backoffs before a worker gives up on its range",
    )
    p.add_argument(
        "--checkpoint", default=None, help="path to a resume checkpoint JSON"
    )
    p.add_argument(
        "--resume", action="store_true", help="resume each worker from its checkpoint"
    )
    p.add_argument(
        "--env-file",
        default=None,
        help="load OCI_DB_* settings from this KEY=VALUE file (default: environment only)",
    )
    args = p.parse_args()
    sys.exit(run(args))


if __name__ == "__main__":
    main()
