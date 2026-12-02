# LTM PgBouncer recall filter (B+) Implementation Plan

> **For Claude:** executing-plans — do tasks in order; TDD red→green; stop after each **Done when**; no mass DELETE; no new modules.

**Spec:** `docs/plans/2026-12-01-ltm-pgbouncer-recall-filter-design.md`  
**Date:** 2026-12-01

**Goal:** Stop sticky PgBouncer/6432 runbook text from entering Victoria prompts via recall (`ОПЫТ` / `РАНЕЕ ОБСУЖДАЛОСЬ` / Omni-RAG / `/run` LTM) unless the user text allows it (B+).

**Architecture:** Pure helpers next to `looks_like_pgbouncer_recipe` in `task_detector.py`; filter **after fetch, before inject**; allow probe = `_user_msg_text` only (never mutated `goal`). Env `VICTORIA_LTM_PGBOUNCER_FILTER` default on; `0`/`false`/`off` = passthrough.

**Tech stack:** existing files only — `task_detector.py`, `victoria_server.py`, `test_first_line_file_reply.py`, `.env.example`.

## File map

| File                                                      | Role                                                                                                                      |
| --------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------- |
| `src/agents/bridge/task_detector.py` (~1792)              | `user_allows_pgbouncer_recall`, `filter_pgbouncer_recall_chunks`, `filter_pgbouncer_recall_joined`                        |
| `src/agents/bridge/victoria_server.py`                    | Import + wire chat experience/LTM/Omni-RAG; `_fetch_experience_lessons`; `_get_long_term_memory_context` + `/run` callers |
| `knowledge_os/tests/test_first_line_file_reply.py` (~630) | 7 fixtures                                                                                                                |
| `.env.example`                                            | Document env flag                                                                                                         |

## Task 1: TDD red → green helpers (~25 min)

**Steps:**

1. Extend `test_first_line_file_reply.py` beside `test_looks_like_pgbouncer_recipe` with 7 cases from spec §7.
2. Allow regex (case-insensitive):  
   `pgbouncer|pgbounce|default_pool_size|6432|pgbouncer\.ini|\bpool_mode\b|\bpool_size\b` — **no** bare `\bpool\b`.
3. Red:  
   `python -m pytest knowledge_os/tests/test_first_line_file_reply.py -k 'pgbouncer_recall or looks_like_pgbouncer' -q`
4. Implement helpers in `task_detector.py` after `looks_like_pgbouncer_recipe`:
   - `user_allows_pgbouncer_recall(user_text) -> bool`
   - `filter_pgbouncer_recall_chunks(chunks, user_text) -> list[str]`
   - `filter_pgbouncer_recall_joined(text, user_text, sep="\n\n") -> str`
   - Env: `VICTORIA_LTM_PGBOUNCER_FILTER` default `1`; off if `0`/`false`/`off`
5. Re-run until green.

**Done when:** 7 fixtures green; no `victoria_server` wiring yet.

## Task 2: Wire experience (~20 min)

**Steps:**

1. Import helpers next to `looks_like_pgbouncer_recipe` in `victoria_server.py`.
2. `_fetch_experience_lessons(goal_text, limit=3, *, user_text="")` — filter return with `user_text`, **never** `goal_text` for allow.
3. Chat (~14792): `user_text=_user_msg_text`; empty after filter → skip `ОПЫТ` inject.
4. Callers ~16303 / ~16885: leave default `""` (recipes drop; safe). Wave-1 does not require allow on autonomous/plan.
5. Log: `[VICTORIA_BLEED] LTM/recall filtered N source=experience`

**Done when:** Chat experience filtered before goal mutation; fixture #6 semantics preserved.

## Task 3: Wire LTM chat + `/run` (~25 min)

**Steps:**

1. Chat (~14828–14838):  
   `memory_context = filter_pgbouncer_recall_joined(memory_context, _user_msg_text)`  
   Empty → skip `РАНЕЕ ОБСУЖДАЛОСЬ`.
2. `_get_long_term_memory_context(..., *, user_text="")` — filter joined ctx before return.
3. `/run` callers (~9356, ~13333, ~13343): pass original user/goal as `user_text=` (pre-enrichment).
4. Log `source=ltm` / `ltm_chat`.

**Done when:** Both chat inline LTM and `/run` LTM filter; no empty prefix inject.

## Task 4: Wire Omni-RAG (~15 min)

**Steps:**

1. After `knowledge_text` strip (~14910), before inject (~14912):  
   `knowledge_text = filter_pgbouncer_recall_joined(knowledge_text, _user_msg_text, sep="\n---\n")`  
   (`format_result_text` joins hits with `\n---\n` — **not** default `\n\n`.)
2. Allow always `_user_msg_text`, never mutated `goal`.
3. Empty → skip `КОНТЕКСТ ИЗ БАЗЫ ЗНАНИЙ`.
4. Log `source=omni_rag`.
5. Do **not** change `enhanced_search.format_result_text` in wave-1.

**Done when:** Omni-RAG inject filtered once with correct separator.

## Task 5: Verify + rollback (~20 min)

**Steps:**

1. `python -m pytest knowledge_os/tests/test_first_line_file_reply.py -k 'pgbouncer' -q`
2. Spot-check evidence/crystals tests still green (no edits there).
3. Acceptance: env on → 0 recipe for non-allow user; env=`0` → passthrough; no `DELETE` in diff.
4. Pulse: `curl -s localhost:8010/health` → ok; `pending/in_progress/queued=0`.
5. Rollback: `VICTORIA_LTM_PGBOUNCER_FILTER=0` (+ restart victoria-agent if needed).

**Done when:** Tests green; pulse idle; kill-switch verified once.

## Task 6: Env note (~10 min)

**Steps:**

1. `.env.example`: `# VICTORIA_LTM_PGBOUNCER_FILTER=1  # 0/false/off = passthrough`
2. Update design doc status → implemented / plan executed (when code lands).
3. Do **not** touch: `skill_experience_loop`, `victoria_enhanced` LTM, crystals, corpus, `test_enhanced_search_quality_gate.py`.

**Done when:** Flag discoverable; wave-1 scope intact.

## Pre-mortem (carry from spec)

1. Wire only `/run` → chat still bleeds → Task 3 forces chat inline.
2. Omni-RAG wrong sep `\n\n` → never drops hits → Task 4 uses `\n---\n`.
3. Allow on mutated `goal` → Task 2/4 probe `_user_msg_text` + fixture #6.

## Out of scope (defer)

- `skill_experience_loop` twin
- `victoria_enhanced.solve` LTM
- Crystal deny change / corpus DELETE
- Fast-path RAG banner at ~15499 (different string; same class — backlog)
- Filtering inside `enhanced_search` before `format_result_text`
