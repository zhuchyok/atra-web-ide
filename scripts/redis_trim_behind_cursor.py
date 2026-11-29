#!/usr/bin/env python3
"""Trim Redis expert stream history behind last-delivered-id (safe-by-default).

Default: --dry-run (observe only). Writes require --apply AND all guards green.

Guards before any write:
  1) PG tasks pending/in_progress/queued == 0
  2) XPENDING expert_workers == 0 on each target stream
  3) dry-run prints behind_count (id <= last-delivered-id)

Streams (fixed set):
  Анастасия, Дмитрий, Алексей, Адриан, Георгий, Ирина
  → stream:expert_tasks:<name>

Usage:
  python3 scripts/redis_trim_behind_cursor.py
  python3 scripts/redis_trim_behind_cursor.py --apply   # only if guards_ok
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from typing import Any

EXPERTS = ("Анастасия", "Дмитрий", "Алексей", "Адриан", "Георгий", "Ирина")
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


def run(cmd: list[str], timeout: int = 60) -> tuple[int, str, str]:
    p = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)
    return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()


def redis(*args: str, timeout: int = 60) -> tuple[int, str, str]:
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
    ok = pending == 0 and in_progress == 0 and queued == 0
    return {
        "ok": ok,
        "pending": pending,
        "in_progress": in_progress,
        "queued": queued,
    }


def xpending_count(stream: str) -> tuple[int | None, str | None]:
    code, out, err = redis("XPENDING", stream, GROUP)
    if code != 0:
        # Empty / missing group → treat as error for safety
        return None, err or out or "xpending_failed"
    # XPENDING summary: pending consumers min-id max-id [consumers...]
    first = (out.splitlines()[0] if out else "0").strip()
    # When pending=0 redis-cli may print just "0"
    return to_int(first.split()[0] if first else "0"), None


def count_behind(stream: str, last_id: str) -> int:
    """Count entries with id <= last-delivered-id via XRANGE (accurate)."""
    if not last_id or last_id in ("0-0", "0"):
        return 0
    code, out, _err = redis("XRANGE", stream, "-", last_id, timeout=120)
    if code != 0:
        return -1
    if not out:
        return 0
    # Each entry: id\nfield\nvalue\n... — count lines that look like stream IDs
    n = 0
    lines = out.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if "-" in line and line.split("-", 1)[0].isdigit():
            n += 1
            # skip field/value pairs until next id-like or end — XRANGE RESP flat:
            # id, field, value, [field, value...]
            i += 1
            while i < len(lines):
                nxt = lines[i].strip()
                if "-" in nxt and nxt.split("-", 1)[0].isdigit():
                    break
                i += 1
            continue
        i += 1
    return n


def behind_estimate(xlen: int, lag: int | None) -> int:
    if lag is None:
        return -1
    return max(0, xlen - lag)


def inspect_stream(name: str) -> dict[str, Any]:
    stream = f"stream:expert_tasks:{name}"
    row: dict[str, Any] = {
        "expert": name,
        "stream": stream,
        "last_delivered_id": None,
        "xlen": None,
        "lag": None,
        "pending": None,
        "behind_count": None,
        "behind_estimate": None,
        "guards_ok": False,
        "error": None,
    }

    c_xlen, xlen_out, xlen_err = redis("XLEN", stream)
    if c_xlen != 0:
        row["error"] = xlen_err or xlen_out or "xlen_failed"
        return row
    xlen = to_int(xlen_out)
    row["xlen"] = xlen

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
    lag = to_int(target.get("lag", "0")) if target.get("lag") not in (None, "") else None
    # XINFO pending is PEL size; cross-check with XPENDING
    info_pending = to_int(target.get("pending", "0"))

    pend, pend_err = xpending_count(stream)
    if pend_err is not None:
        row["error"] = pend_err
        row["last_delivered_id"] = last_id
        row["lag"] = lag
        return row

    row["last_delivered_id"] = last_id
    row["lag"] = lag if lag is not None else to_int(target.get("lag", "0"))
    row["pending"] = pend if pend is not None else info_pending

    est = behind_estimate(xlen, row["lag"])
    row["behind_estimate"] = est
    # Prefer estimate (xlen-lag); for small streams also verify with XRANGE
    if xlen <= 5000:
        counted = count_behind(stream, last_id)
        row["behind_count"] = counted if counted >= 0 else est
    else:
        row["behind_count"] = est

    row["guards_ok"] = row["pending"] == 0
    return row


def next_stream_id(stream_id: str) -> str | None:
    """Successor ID so XTRIM MINID deletes entries with id <= stream_id.

    Redis XTRIM MINID threshold deletes ids *strictly lower than* threshold
    (paren exclusive form is invalid on Redis 7.4 XTRIM).
    """
    if not stream_id or "-" not in stream_id:
        return None
    ms, seq = stream_id.split("-", 1)
    if not ms.isdigit() or not seq.isdigit():
        return None
    return f"{ms}-{int(seq) + 1}"


def apply_trim(stream: str, last_id: str) -> tuple[bool, str]:
    """Trim entries with id <= last-delivered-id. Never called without --apply."""
    if not last_id or last_id in ("0-0", "0"):
        return True, "noop_empty_cursor"
    threshold = next_stream_id(last_id)
    if threshold is None:
        return False, f"bad_last_id:{last_id}"
    # MINID <threshold → evicts id < next(last) ≡ id <= last-delivered-id
    code, out, err = redis("XTRIM", stream, "MINID", "=", threshold)
    text = (out or err or "").strip()
    if code != 0 or text.upper().startswith("ERR"):
        return False, text or "xtrim_failed"
    return True, text or "0"


def main() -> int:
    ap = argparse.ArgumentParser(description="Trim Redis stream history behind last-delivered-id")
    ap.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Observe only (default)",
    )
    ap.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Perform XTRIM (requires all guards green)",
    )
    args = ap.parse_args()
    # --apply disables dry-run; without --apply always dry-run
    dry_run = not args.apply

    print("=== redis_trim_behind_cursor ===")
    print(f"mode: {'DRY-RUN' if dry_run else 'APPLY'}")
    print(f"group: {GROUP}")
    print(f"streams: {len(EXPERTS)}")
    print()

    pg = pg_queue_guard()
    print(
        f"PG queue: pending={pg.get('pending')} in_progress={pg.get('in_progress')} "
        f"queued={pg.get('queued')} ok={pg.get('ok')} "
        f"{'(error: ' + str(pg.get('error')) + ')' if pg.get('error') else ''}"
    )
    print()

    rows: list[dict[str, Any]] = []
    for name in EXPERTS:
        rows.append(inspect_stream(name))

    # Table header
    hdr = (
        f"{'expert':<12} {'last-delivered-id':<24} {'xlen':>8} {'lag':>8} "
        f"{'behind':>8} {'pend':>6} {'guards_ok':>10}"
    )
    print(hdr)
    print("-" * len(hdr))

    all_stream_guards = True
    for r in rows:
        if r.get("error"):
            all_stream_guards = False
            print(
                f"{r['expert']:<12} {'ERR':<24} {str(r.get('xlen')):>8} "
                f"{str(r.get('lag')):>8} {str(r.get('behind_count')):>8} "
                f"{str(r.get('pending')):>6} {'no':>10}  # {r['error']}"
            )
            continue
        gok = bool(r.get("guards_ok"))
        all_stream_guards = all_stream_guards and gok
        print(
            f"{r['expert']:<12} {str(r.get('last_delivered_id')):<24} "
            f"{r.get('xlen'):>8} {r.get('lag'):>8} {r.get('behind_count'):>8} "
            f"{r.get('pending'):>6} {'yes' if gok else 'no':>10}"
        )

    guards_ok = bool(pg.get("ok")) and all_stream_guards
    print()
    print(f"guards_ok (PG + all XPENDING==0): {'yes' if guards_ok else 'no'}")
    total_behind = sum(int(r.get("behind_count") or 0) for r in rows if not r.get("error"))
    print(f"total behind_count: {total_behind}")

    if dry_run:
        print()
        print("DRY-RUN complete — no XTRIM/XDEL performed.")
        return 0

    if not guards_ok:
        print("REFUSING --apply: guards not green.", file=sys.stderr)
        return 2

    print()
    print("APPLY: XTRIM MINID next(last-delivered-id) …")
    failed = 0
    results: list[dict[str, Any]] = []
    for r in rows:
        before_xlen = r.get("xlen")
        before_lag = r.get("lag")
        behind = r.get("behind_count")
        if r.get("error"):
            failed += 1
            results.append(
                {
                    **r,
                    "deleted": None,
                    "xlen_after": None,
                    "lag_after": None,
                    "status": "skip_error",
                }
            )
            continue
        ok, msg = apply_trim(r["stream"], str(r["last_delivered_id"]))
        deleted = to_int(msg) if ok and str(msg).isdigit() else None
        after = inspect_stream(r["expert"])
        status = "ok" if ok else "FAIL"
        print(
            f"  {r['stream']}: {status} deleted={deleted if deleted is not None else msg} "
            f"xlen {before_xlen}->{after.get('xlen')} lag {before_lag}->{after.get('lag')}"
        )
        if not ok:
            failed += 1
        results.append(
            {
                "expert": r["expert"],
                "xlen_before": before_xlen,
                "xlen_after": after.get("xlen"),
                "lag_before": before_lag,
                "lag_after": after.get("lag"),
                "behind": behind,
                "deleted": deleted,
                "status": status,
            }
        )

    print()
    rh = (
        f"{'expert':<12} {'xlen_b':>8} {'xlen_a':>8} {'lag_b':>8} {'lag_a':>8} "
        f"{'behind':>8} {'deleted':>8} {'status':>8}"
    )
    print(rh)
    print("-" * len(rh))
    for t in results:
        print(
            f"{t['expert']:<12} {str(t.get('xlen_before')):>8} {str(t.get('xlen_after')):>8} "
            f"{str(t.get('lag_before')):>8} {str(t.get('lag_after')):>8} "
            f"{str(t.get('behind')):>8} {str(t.get('deleted')):>8} {str(t.get('status')):>8}"
        )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
