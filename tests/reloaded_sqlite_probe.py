"""Standalone synthetic SQLite contention probe. Pass a new directory.

This uses four spawned Python processes, a synthetic schema, and no Bridge
Home, native CLI, credentials, or external service.
"""

from __future__ import annotations

import argparse
import multiprocessing
import os
import sqlite3
import statistics
import time
from contextlib import closing
from pathlib import Path
from typing import Any


def writer(
    slot: int, database: Path, barrier: Any, queue: Any, *, timeout_ms: int, loops: int, hold_ms: int, forced: bool
) -> None:
    samples = []
    busy = 0
    try:
        with closing(sqlite3.connect(database, timeout=timeout_ms / 1000, isolation_level=None)) as conn:
            for round_index in range(loops):
                leader = forced and slot == 0
                if leader:
                    conn.execute("BEGIN IMMEDIATE")
                barrier.wait(8)
                started = time.perf_counter_ns()
                try:
                    if not leader:
                        conn.execute("BEGIN IMMEDIATE")
                    conn.execute("INSERT INTO synthetic(slot, round) VALUES (?, ?)", (slot, round_index))
                    conn.execute("SELECT count(*) FROM synthetic").fetchone()
                    if not forced or leader:
                        time.sleep(hold_ms / 1000)
                    conn.execute("COMMIT")
                except sqlite3.OperationalError as exc:
                    code = getattr(exc, "sqlite_errorcode", None)
                    if code is None or code & 0xFF not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                        raise
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    busy += 1
                finally:
                    samples.append((started, (time.perf_counter_ns() - started) / 1_000_000))
                barrier.wait(8)
        queue.put({"slot": slot, "pid": os.getpid(), "busy": busy, "samples": samples, "error": None})
    except Exception as exc:
        queue.put({"slot": slot, "pid": os.getpid(), "error": str(exc)})
        barrier.abort()


def probe(root: Path, journal: str, layout: str, forced: bool, loops: int) -> dict:
    root.mkdir()
    databases = []
    for slot in range(4):
        home = root / (f"home-{slot}" if layout == "split" else "shared-home")
        home.mkdir(exist_ok=True)
        databases.append(home / "synthetic.sqlite3")
    for database in set(databases):
        with closing(sqlite3.connect(database)) as conn:
            actual = conn.execute(f"PRAGMA journal_mode={journal}").fetchone()[0]
            if actual.lower() != journal.lower():
                raise RuntimeError(f"requested journal {journal}, got {actual}")
            conn.execute("CREATE TABLE synthetic(slot INTEGER, round INTEGER, PRIMARY KEY(slot, round))")
            conn.commit()

    timeout_ms = 20 if forced else 1500
    hold_ms = 100 if forced else 8
    ctx = multiprocessing.get_context("spawn")
    barrier, queue = ctx.Barrier(4), ctx.Queue()
    workers = [
        ctx.Process(
            target=writer,
            args=(slot, database, barrier, queue),
            kwargs={"timeout_ms": timeout_ms, "loops": loops, "hold_ms": hold_ms, "forced": forced},
        )
        for slot, database in enumerate(databases)
    ]
    started = []
    try:
        for process in workers:
            process.start()
            started.append(process)
        results = [queue.get(timeout=max(15, loops)) for _ in workers]
        for process in started:
            process.join(timeout=8)
        if any(process.exitcode != 0 for process in started) or any(row["error"] for row in results):
            raise RuntimeError(f"sample failed: {results}")
    finally:
        for process in started:
            if process.is_alive():
                process.terminate()
                process.join(timeout=8)
        queue.close()
        queue.join_thread()

    counts = []
    checks = []
    for database in sorted(set(databases)):
        with closing(sqlite3.connect(database)) as conn:
            counts.append(conn.execute("SELECT count(*) FROM synthetic").fetchone()[0])
            checks.append(conn.execute("PRAGMA integrity_check").fetchone()[0])
    results.sort(key=lambda row: row["slot"])
    latencies = sorted(float(duration) for row in results for _, duration in row["samples"])
    skew = []
    for index in range(loops):
        starts = [row["samples"][index][0] for row in results]
        skew.append((max(starts) - min(starts)) / 1_000_000)
    busy = sum(row["busy"] for row in results)
    assert sum(counts) + busy == 4 * loops
    assert all(check == "ok" for check in checks)
    if forced and layout == "shared":
        assert busy > 0, "forced contention did not produce a busy observation"
    else:
        assert busy == 0
    return {
        "journal": journal,
        "layout": layout,
        "forced": forced,
        "processes": len(results),
        "workers": [{key: row[key] for key in ("slot", "pid", "busy")} for row in results],
        "loops_per_process": loops,
        "timeout_ms": timeout_ms,
        "transaction_hold_ms": hold_ms,
        "busy": busy,
        "rows_per_database": counts,
        "integrity_check": checks,
        "barrier_start_skew_max_ms": max(skew),
        "latency_median_ms": statistics.median(latencies),
        "latency_p95_ms": latencies[(95 * len(latencies) + 99) // 100 - 1],
        "latency_max_ms": latencies[-1],
        "worker_exit_codes": [process.exitcode for process in workers],
    }


def main() -> None:
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("new_directory", type=Path)
    args = parser.parse_args()
    root = args.new_directory
    root.mkdir()
    rows = []
    for journal in ("delete", "wal"):
        for layout in ("shared", "split"):
            for forced in (False, True):
                name = f"{journal}-{layout}-{'forced' if forced else 'normal'}"
                row = probe(root / name, journal, layout, forced, loops=12)
                rows.append(row)
                (root / f"{name}.json").write_text(json.dumps(row, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"sqlite_version": sqlite3.sqlite_version, "runs": rows}, indent=2))


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
