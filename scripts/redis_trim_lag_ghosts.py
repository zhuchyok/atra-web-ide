#!/usr/bin/env python3
"""Classify / optionally XDEL undelivered lag ghosts (safe-by-default).

Undelivered window = XRANGE after last-delivered-id (exclusive) → +.
Policy missing=ghost:
  DELETE if PG status in {completed, failed, cancelled} OR task_id absent from PG
  KEEP   if PG status in {pending, in_progress, queued} OR task_id unparseable
  KEEP   any other / unknown status (fail-closed)

Guards (abort entirely — no classify for apply, dry-run reports abort):
  1) PG tasks pending/in_progress/queued == 0
  2) XPENDING expert_workers == 0 on each target stream

Apply path: XDEL msg ids in batches — never XTRIM MINID
  (XTRIM would delete without per-msg classify).

Streams (fixed set, 18):
  Анастасия, Дмитрий, Алексей, Адриан, Георгий, Ирина,
  Артур, Натан, Вероника, Виктор, Макс, Артем,
  Александр, Марк, Елена, Наталья, Станислав, Кирилл
  → stream:expert_tasks:<name>

Usage:
  python3 scripts/redis_trim_lag_ghosts.py              # dry-run (default)
  python3 scripts/redis_trim_lag_ghosts.py --dry-run
  python3 scripts/redis_trim_lag_ghosts.py --apply      # only if guards_ok
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from typing import Any
from uuid import UUID

EXPERTS = (
    "Анастасия",
    "Дмитрий",
    "Алексей",
    "Адриан",
    "Георгий",
    "Ирина",
    "Артур",
    "Натан",
    "Вероника",
    "Виктор",
    "Макс",
    "Артем",
    "Александр",
    "Марк",
    "Елена",
    "Наталья",
    "Станислав",
    "Кирилл",
)
GROUP = "expert_workers"
REDIS = ["docker", "exec", "knowledge_os_redis", "redis-cli", "-s", "/data/redis.sock"]
PG = [
    "docker",
    "exec",
    "knowledge_postgres",
    "psql",
    "-U",
    "admin",
    "-d",
    "knowledge_os",
    "-Atc",
]
DELETE_STATUSES = frozenset({"completed", "failed", "cancelled"})
KEEP_ACTIVE = frozenset({"pending", "in_progress", "queued"})
UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
XRANGE_COUNT = 200
XDEL_BATCH = 100
KEEP_REASON_SAMPLE = 8


def run(cmd: list[str], timeout: int = 120) -> tuple[int, str, str]:
    p = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)
    return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()


def redis(*args: str, timeout: int = 120) -> tuple[int, str, str]:
    return run([*REDIS, *args], timeout=timeout)


def to_int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except Exception:
        return default


def parse_xinfo_groups(raw: str) -> list[dict[str, str]]:
    lines = [x.strip() for x in (raw or "").splitlines() if x.strip()]
    groups: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for i in range(0, len(lines) - 1, 2):
        key, value = lines[i], lines[i + 1]
        if key == "name" and current:
            groups.append(current)
            current = {}
        current[key] = value
    if current:
        groups.append(current)
    return [g for g in groups if g]


def is_stream_id(line: str) -> bool:
    if "-" not in line:
        return False
    ms, _, seq = line.partition("-")
    return ms.isdigit() and seq.isdigit()


def pg_queue_guard() -> dict[str, Any]:
    sql = (
        "SELECT "
        "COUNT(*) FILTER (WHERE status='pending'),"
        "COUNT(*) FILTER (WHERE status='in_progress'),"
        "COUNT(*) FILTER (WHERE status='queued') "
        "FROM tasks;"
    )
    code, out, err = run([*PG, sql], timeout=60)
    if code != 0 or not out:
        return {"ok": False, "error": err or out or "psql_failed"}
    parts = out.split("|")
    if len(parts) < 3:
        return {"ok": False, "error": f"unexpected_sql:{out}"}
    pending, in_progress, queued = (to_int(parts[0]), to_int(parts[1]), to_int(parts[2]))
    active = pending + in_progress + queued
    return {
        "ok": active == 0,
        "pending": pending,
        "in_progress": in_progress,
        "queued": queued,
        "active": active,
    }


def xpending_count(stream: str) -> tuple[int | None, str | None]:
    code, out, err = redis("XPENDING", stream, GROUP)
    if code != 0:
        return None, err or out or "xpending_failed"
    first = (out.splitlines()[0] if out else "0").strip()
    return to_int(first.split()[0] if first else "0"), None


def exclusive_after(last_id: str) -> str:
    """Redis exclusive range start after last-delivered-id."""
    if not last_id or last_id in ("0-0", "0"):
        return "-"
    return f"({last_id}"


def parse_entries(raw: str) -> list[tuple[str, dict[str, str]]]:
    """Parse redis-cli flat XRANGE output → [(id, {field: value}), ...]."""
    lines = [x for x in (raw or "").splitlines()]
    entries: list[tuple[str, dict[str, str]]] = []
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if not is_stream_id(line):
            i += 1
            continue
        msg_id = line
        fields: dict[str, str] = {}
        i += 1
        while i < len(lines):
            nxt = lines[i].strip()
            if is_stream_id(nxt):
                break
            if i + 1 < len(lines) and not is_stream_id(lines[i + 1].strip()):
                fields[nxt] = lines[i + 1]
                i += 2
            else:
                i += 1
        entries.append((msg_id, fields))
    return entries


def extract_task_id(fields: dict[str, str]) -> str | None:
    """Parse task_id from top-level field or JSON payload. None if unparseable."""
    direct = (fields.get("task_id") or "").strip()
    if direct:
        try:
            return str(UUID(direct))
        except Exception:
            m = UUID_RE.search(direct)
            if m:
                try:
                    return str(UUID(m.group(0)))
                except Exception:
                    pass

    payload = fields.get("payload")
    if not payload:
        return None
    try:
        data = json.loads(payload)
    except Exception:
        m = UUID_RE.search(payload)
        if not m:
            return None
        try:
            return str(UUID(m.group(0)))
        except Exception:
            return None
    if not isinstance(data, dict):
        return None
    tid = data.get("task_id")
    if tid is None:
        return None
    try:
        return str(UUID(str(tid)))
    except Exception:
        m = UUID_RE.search(str(tid))
        if not m:
            return None
        try:
            return str(UUID(m.group(0)))
        except Exception:
            return None


def pg_statuses(task_ids: list[str]) -> dict[str, str]:
    """Batch lookup id → status. Missing ids absent from result (= ghost)."""
    if not task_ids:
        return {}
    # Dedup preserve order
    seen: set[str] = set()
    uniq: list[str] = []
    for t in task_ids:
        if t not in seen:
            seen.add(t)
            uniq.append(t)

    out_map: dict[str, str] = {}
    # Chunk to keep SQL manageable
    chunk = 400
    for i in range(0, len(uniq), chunk):
        part = uniq[i : i + chunk]
        # UUID literal list — ids already validated as UUID strings
        lit = ",".join(f"'{t}'::uuid" for t in part)
        sql = f"SELECT id::text, status FROM tasks WHERE id IN ({lit});"
        code, out, err = run([*PG, sql], timeout=120)
        if code != 0:
            raise RuntimeError(f"pg_lookup_failed: {err or out}")
        for line in (out or "").splitlines():
            if "|" not in line:
                continue
            tid, status = line.split("|", 1)
            out_map[tid.strip()] = status.strip()
    return out_map


def classify(
    task_id: str | None, status_map: dict[str, str]
) -> tuple[str, str]:
    """Return (action, reason) where action is delete|keep."""
    if not task_id:
        return "keep", "unparseable_task_id"
    st = status_map.get(task_id)
    if st is None:
        return "delete", "missing_pg_ghost"
    if st in DELETE_STATUSES:
        return "delete", f"terminal:{st}"
    if st in KEEP_ACTIVE:
        return "keep", f"active:{st}"
    return "keep", f"unknown_status:{st}"


def xrange_undelivered(stream: str, last_id: str) -> list[tuple[str, dict[str, str]]]:
    """Paginate XRANGE after last-delivered-id."""
    start = exclusive_after(last_id)
    all_entries: list[tuple[str, dict[str, str]]] = []
    cursor = start
    while True:
        code, out, err = redis(
            "XRANGE", stream, cursor, "+", "COUNT", str(XRANGE_COUNT), timeout=180
        )
        if code != 0:
            raise RuntimeError(f"xrange_failed:{stream}:{err or out}")
        batch = parse_entries(out)
        if not batch:
            break
        all_entries.extend(batch)
        last_batch_id = batch[-1][0]
        if len(batch) < XRANGE_COUNT:
            break
        # Continue exclusive after last seen
        cursor = f"({last_batch_id}"
    return all_entries


def inspect_stream_meta(name: str) -> dict[str, Any]:
    stream = f"stream:expert_tasks:{name}"
    row: dict[str, Any] = {
        "expert": name,
        "stream": stream,
        "last_delivered_id": None,
        "xlen": None,
        "lag": None,
        "pending": None,
        "error": None,
    }
    c_xlen, xlen_out, xlen_err = redis("XLEN", stream)
    if c_xlen != 0:
        row["error"] = xlen_err or xlen_out or "xlen_failed"
        return row
    row["xlen"] = to_int(xlen_out)

    c_info, info_out, info_err = redis("XINFO", "GROUPS", stream)
    if c_info != 0:
        row["error"] = info_err or info_out or "xinfo_groups_failed"
        return row
    groups = parse_xinfo_groups(info_out)
    target = next((g for g in groups if g.get("name") == GROUP), None)
    if target is None:
        row["error"] = "missing_group_expert_workers"
        return row

    last_id = target.get("last-delivered-id") or target.get("last_delivered_id") or "0-0"
    lag = to_int(target.get("lag", "0")) if target.get("lag") not in (None, "") else 0
    pend, pend_err = xpending_count(stream)
    if pend_err is not None:
        row["error"] = pend_err
        row["last_delivered_id"] = last_id
        row["lag"] = lag
        return row

    row["last_delivered_id"] = last_id
    row["lag"] = lag
    row["pending"] = pend
    return row


def xdel_batch(stream: str, ids: list[str]) -> tuple[int, str]:
    deleted = 0
    for i in range(0, len(ids), XDEL_BATCH):
        chunk = ids[i : i + XDEL_BATCH]
        code, out, err = redis("XDEL", stream, *chunk, timeout=180)
        if code != 0:
            return deleted, err or out or "xdel_failed"
        deleted += to_int(out)
    return deleted, "ok"


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Classify/XDEL undelivered lag ghosts (missing=ghost policy)"
    )
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Classify only (default when neither flag is set)",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="XDEL classified ghosts (requires all guards green)",
    )
    args = ap.parse_args()
    # Safe-by-default: only --apply mutates; bare invocation is dry-run.
    dry_run = not args.apply

    print("=== redis_trim_lag_ghosts ===")
    print(f"mode: {'DRY-RUN' if dry_run else 'APPLY'}")
    print("policy: missing=ghost")
    print(f"group: {GROUP}")
    print(f"streams: {len(EXPERTS)}")
    print()

    pg = pg_queue_guard()
    print(
        f"PG queue: pending={pg.get('pending')} in_progress={pg.get('in_progress')} "
        f"queued={pg.get('queued')} active={pg.get('active')} ok={pg.get('ok')} "
        f"{'(error: ' + str(pg.get('error')) + ')' if pg.get('error') else ''}"
    )

    metas: list[dict[str, Any]] = []
    for name in EXPERTS:
        metas.append(inspect_stream_meta(name))

    print()
    hdr = (
        f"{'expert':<12} {'last-delivered-id':<24} {'xlen':>8} {'lag':>8} {'pend':>6}"
    )
    print(hdr)
    print("-" * len(hdr))
    any_xpending = False
    meta_errors = False
    for m in metas:
        if m.get("error"):
            meta_errors = True
            print(
                f"{m['expert']:<12} {'ERR':<24} {str(m.get('xlen')):>8} "
                f"{str(m.get('lag')):>8} {str(m.get('pending')):>6}  # {m['error']}"
            )
            continue
        pend = m.get("pending")
        if pend is None or pend > 0:
            any_xpending = True
        print(
            f"{m['expert']:<12} {str(m.get('last_delivered_id')):<24} "
            f"{m.get('xlen'):>8} {m.get('lag'):>8} {pend:>6}"
        )

    guards_ok = bool(pg.get("ok")) and not any_xpending and not meta_errors
    print()
    print(f"guards_ok (PG active==0 + all XPENDING==0): {'yes' if guards_ok else 'no'}")

    if not guards_ok:
        print()
        print("ABORT: PG active>0 or XPENDING>0 or stream meta error — no classify/XDEL.")
        return 2

    # --- classify undelivered ---
    per_stream: list[dict[str, Any]] = []
    all_task_ids: list[str] = []
    # First pass: collect entries + task_ids
    entries_by_stream: dict[str, list[tuple[str, str | None]]] = {}
    for m in metas:
        stream = m["stream"]
        try:
            entries = xrange_undelivered(stream, str(m["last_delivered_id"]))
        except RuntimeError as e:
            print(f"ABORT: {e}", file=sys.stderr)
            return 2
        parsed: list[tuple[str, str | None]] = []
        for msg_id, fields in entries:
            tid = extract_task_id(fields)
            parsed.append((msg_id, tid))
            if tid:
                all_task_ids.append(tid)
        entries_by_stream[stream] = parsed

    try:
        status_map = pg_statuses(all_task_ids)
    except RuntimeError as e:
        print(f"ABORT: {e}", file=sys.stderr)
        return 2

    total_undelivered = 0
    total_delete = 0
    total_keep = 0
    delete_ids_by_stream: dict[str, list[str]] = {}

    print()
    print("--- per-stream classification ---")
    for m in metas:
        stream = m["stream"]
        expert = m["expert"]
        parsed = entries_by_stream[stream]
        would_delete: list[str] = []
        would_keep = 0
        reason_counter: Counter[str] = Counter()
        keep_samples: list[str] = []

        for msg_id, tid in parsed:
            action, reason = classify(tid, status_map)
            if action == "delete":
                would_delete.append(msg_id)
                reason_counter[reason] += 1
            else:
                would_keep += 1
                reason_counter[reason] += 1
                if len(keep_samples) < KEEP_REASON_SAMPLE:
                    keep_samples.append(f"{msg_id}:{reason}:tid={tid or '-'}")

        n = len(parsed)
        total_undelivered += n
        total_delete += len(would_delete)
        total_keep += would_keep
        delete_ids_by_stream[stream] = would_delete

        row = {
            "expert": expert,
            "stream": stream,
            "undelivered": n,
            "would_delete": len(would_delete),
            "would_keep": would_keep,
            "keep_reasons_sample": keep_samples,
            "reason_counts": dict(reason_counter),
        }
        per_stream.append(row)

        print(
            f"{expert:<12} undelivered={n} would_delete={len(would_delete)} "
            f"would_keep={would_keep}"
        )
        if keep_samples:
            print(f"  keep_reasons sample ({len(keep_samples)}):")
            for s in keep_samples:
                print(f"    {s}")
        else:
            print("  keep_reasons sample: (none)")
        # compact reason tallies
        if reason_counter:
            tallies = ", ".join(f"{k}={v}" for k, v in sorted(reason_counter.items()))
            print(f"  reasons: {tallies}")

    print()
    print("=== TOTALS ===")
    print(f"undelivered:   {total_undelivered}")
    print(f"would_delete:  {total_delete}")
    print(f"would_keep:    {total_keep}")

    if dry_run:
        print()
        print("DRY-RUN complete — no XDEL performed.")
        return 0

    # APPLY: XDEL only
    print()
    print(f"APPLY: XDEL in batches of {XDEL_BATCH} …")
    failed = 0
    deleted_total = 0
    for m in metas:
        stream = m["stream"]
        ids = delete_ids_by_stream.get(stream, [])
        if not ids:
            print(f"  {stream}: noop (0)")
            continue
        n, msg = xdel_batch(stream, ids)
        deleted_total += n
        status = "ok" if msg == "ok" else f"FAIL:{msg}"
        if msg != "ok":
            failed += 1
        print(f"  {stream}: {status} deleted={n}/{len(ids)}")

    print()
    print(f"deleted_total: {deleted_total}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
